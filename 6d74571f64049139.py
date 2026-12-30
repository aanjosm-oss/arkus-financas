#!/usr/bin/env python3
"""ARKUS-Finanças - MVP (pessoa física) com login, sessão e dados isolados por usuário.

Somente biblioteca padrão do Python (nada para instalar).
Rodar:  python3 app.py    e abrir  http://localhost:8000
"""
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

APP_DIR = os.path.dirname(os.path.abspath(__file__))
# Dados ficam fora de artifacts/ (que pode ser compartilhado por link).
DATA_DIR = os.environ.get("ARKUS_DATA") or os.path.join(os.path.expanduser("~"), "ARKUS-Financas-Dados")
DB = os.path.join(DATA_DIR, "arkus_financas_v2.db")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
OUTBOX_DIR = os.path.join(DATA_DIR, "outbox")
BACKUPS_KEEP = 20
PORT = int(os.environ.get("ARKUS_PORT") or os.environ.get("PORT") or "8000")
HOST = os.environ.get("ARKUS_HOST", "127.0.0.1")  # na nuvem, o Dockerfile define 0.0.0.0
PUBLIC_URL = os.environ.get("ARKUS_PUBLIC_URL", f"http://localhost:{PORT}").rstrip("/")
# Cookie Secure (só HTTPS) quando o endereço público é https:// ou quando ARKUS_HTTPS=1.
COOKIE_SECURE = os.environ.get("ARKUS_HTTPS") == "1" or PUBLIC_URL.startswith("https://")
RESEND_KEY = os.environ.get("RESEND_API_KEY", "")
RESEND_FROM = os.environ.get("ARKUS_EMAIL_FROM", "ARKUS-Finanças <no-reply@arkus.local>")
# "Responder para": onde caem as respostas dos usuários. Vazio = a resposta vai para o remetente.
RESEND_REPLY_TO = os.environ.get("ARKUS_EMAIL_REPLY_TO", "").strip()
EMAIL_CONFIGURADO = bool(RESEND_KEY) or bool(os.environ.get("ARKUS_SMTP_HOST"))
SESSAO_HORAS = 12
RESET_MINUTOS = 60
TENTATIVAS_MAX = 5
BLOQUEIO_MINUTOS = 15

DEFAULT_CATS = [
    ("Moradia", 25), ("Alimentação", 15), ("Transporte", 13), ("Educação", 10),
    ("Reserva de Emergência", 10), ("Saúde", 8), ("Lazer", 8), ("Cuidados Pessoais", 4),
    ("Vestuário", 3), ("Doações / Presentes", 2), ("Imprevistos / Diversos", 2),
]


class Bloqueio(Exception):
    """Conta temporariamente bloqueada por excesso de tentativas (HTTP 429)."""


def agora():
    return datetime.now()


def iso(dt):
    return dt.isoformat(timespec="seconds")


# ---------- banco ----------
@contextmanager
def conn():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def _migra_empresas(c):
    """Migra bancos antigos, sem perder dados.
    1) empresas: colunas de regime e receita (versões anteriores).
    2) uma empresa por conta (empresas com usuario_id como chave) vira uma linha com id próprio.
    3) meses, custos e percentuais passam a apontar para empresa_id."""
    cols = {r["name"] for r in c.execute("PRAGMA table_info(empresas)")}
    if "regime" not in cols:
        c.execute("ALTER TABLE empresas ADD COLUMN regime TEXT NOT NULL DEFAULT 'presumido'")
    if "receita_anual_informada" not in cols:
        c.execute("ALTER TABLE empresas ADD COLUMN receita_anual_informada REAL NOT NULL DEFAULT 0")
    if "lucro_real_informado" not in cols:
        c.execute("ALTER TABLE empresas ADD COLUMN lucro_real_informado REAL")
    if "base_credito_pis_cofins" not in cols:
        c.execute("ALTER TABLE empresas ADD COLUMN base_credito_pis_cofins REAL")
    if "id" not in cols:
        # banco antigo: usuario_id era a chave primária. Recria a tabela com id próprio e copia tudo.
        c.execute("ALTER TABLE empresas RENAME TO empresas_antiga")
        c.execute("""CREATE TABLE empresas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            cnpj TEXT NOT NULL, razao_social TEXT NOT NULL, nome_fantasia TEXT NOT NULL DEFAULT '',
            uf TEXT NOT NULL DEFAULT '', municipio TEXT NOT NULL DEFAULT '', cnae TEXT NOT NULL DEFAULT '',
            cnae_descricao TEXT NOT NULL DEFAULT '', porte TEXT NOT NULL DEFAULT '', situacao TEXT NOT NULL DEFAULT '',
            segmento TEXT NOT NULL DEFAULT 'Serviços', regime TEXT NOT NULL DEFAULT 'presumido',
            receita_anual_informada REAL NOT NULL DEFAULT 0, lucro_real_informado REAL,
            base_credito_pis_cofins REAL,
            criado_em TEXT NOT NULL)""")
        c.execute("""INSERT INTO empresas (usuario_id, cnpj, razao_social, nome_fantasia, uf, municipio, cnae,
            cnae_descricao, porte, situacao, segmento, regime, receita_anual_informada, lucro_real_informado,
            base_credito_pis_cofins, criado_em)
            SELECT usuario_id, cnpj, razao_social, nome_fantasia, uf, municipio, cnae, cnae_descricao, porte,
                   situacao, segmento, regime, receita_anual_informada, lucro_real_informado,
                   NULL, criado_em
            FROM empresas_antiga""")
        c.execute("DROP TABLE empresas_antiga")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_empresa_cnpj ON empresas(usuario_id, cnpj)")
    # pj_pct de bancos que passaram pela versão anterior pode apontar para a tabela renomeada (empresas_antiga).
    # Essa chave estrangeira quebra a exclusão de conta. Recria a tabela com a FK certa, sem perder linhas.
    fk_pct = [r["table"] for r in c.execute("PRAGMA foreign_key_list(pj_pct)")]
    if "empresas_antiga" in fk_pct or (fk_pct and "empresas" not in fk_pct):
        c.execute("ALTER TABLE pj_pct RENAME TO pj_pct_velha")
        c.execute("""CREATE TABLE pj_pct (
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE,
            chave TEXT NOT NULL,
            pct REAL NOT NULL,
            PRIMARY KEY (empresa_id, chave))""")
        # formato antigo: pj_pct sem empresa_id (o que está em produção). Cada linha vai para a empresa da conta.
        # formato intermediário: já tinha empresa_id. Copia o valor dela.
        cols_velha = {r["name"] for r in c.execute("PRAGMA table_info(pj_pct_velha)")}
        if "empresa_id" in cols_velha:
            c.execute("""INSERT INTO pj_pct (usuario_id, empresa_id, chave, pct)
                         SELECT usuario_id, empresa_id, chave, pct FROM pj_pct_velha WHERE empresa_id IS NOT NULL""")
        else:
            c.execute("""INSERT INTO pj_pct (usuario_id, empresa_id, chave, pct)
                         SELECT v.usuario_id, e.id, v.chave, v.pct
                         FROM pj_pct_velha v JOIN empresas e ON e.usuario_id = v.usuario_id""")
        c.execute("DROP TABLE pj_pct_velha")
    # meses, custos e percentuais: acrescenta empresa_id e liga cada linha à empresa do mesmo usuário.
    # Linha de conta sem empresa cadastrada: não há para onde apontar; ela fica com empresa_id nulo
    # e é listada como órfã, sem ser apagada.
    for tabela in ("pj_meses", "pj_custos", "pj_pct"):
        tcols = {r["name"] for r in c.execute(f"PRAGMA table_info({tabela})")}
        if tcols and "empresa_id" not in tcols:
            c.execute(f"ALTER TABLE {tabela} ADD COLUMN empresa_id INTEGER")
            c.execute(f"""UPDATE {tabela} SET empresa_id = (
                SELECT e.id FROM empresas e WHERE e.usuario_id = {tabela}.usuario_id)""")
    # pj_custos: a coluna empresa_id nasce sem FK em bancos antigos; a exclusão de empresa ainda funciona por cascata
    # na aplicação (rota DELETE de empresa apaga os custos da empresa), então não é recriada aqui.
    # o mês passa a ser único por empresa (e não por conta), para permitir várias empresas na mesma conta.
    # A tabela antiga tinha UNIQUE(usuario_id, mes): recria com UNIQUE(empresa_id, mes) sem perder linhas.
    idx = [r for r in c.execute("PRAGMA index_list(pj_meses)")]
    tem_uniq_novo = False
    for r in idx:
        cols_idx = [x["name"] for x in c.execute(f"PRAGMA index_info({r['name']})")]
        if r["unique"] and cols_idx == ["empresa_id", "mes"]:
            tem_uniq_novo = True
    if not tem_uniq_novo:
        c.execute("ALTER TABLE pj_meses RENAME TO pj_meses_antiga")
        c.execute("""CREATE TABLE pj_meses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE,
            mes TEXT NOT NULL,
            meta_faturamento REAL NOT NULL DEFAULT 0,
            faturamento_real REAL NOT NULL DEFAULT 0,
            UNIQUE(empresa_id, mes))""")
        c.execute("""INSERT INTO pj_meses (id, usuario_id, empresa_id, mes, meta_faturamento, faturamento_real)
            SELECT id, usuario_id, empresa_id, mes, meta_faturamento, faturamento_real FROM pj_meses_antiga""")
        c.execute("DROP TABLE pj_meses_antiga")


def so_digitos(v):
    return re.sub(r"\D", "", str(v or ""))


def cpf_valido(v):
    """True só para CPF com 11 dígitos e os dois dígitos verificadores certos.
    Rejeita sequências repetidas (111.111.111-11), que passam na conta mas não existem."""
    c = so_digitos(v)
    if len(c) != 11 or c == c[0] * 11:
        return False
    for tam in (9, 10):
        soma = sum(int(c[i]) * (tam + 1 - i) for i in range(tam))
        dig = (soma * 10) % 11
        if dig == 10:
            dig = 0
        if dig != int(c[tam]):
            return False
    return True


PRAZO_GUARDA_AUTORIZACAO_DIAS = 730  # 2 anos (decisão do Anderson, 30/12)


def purga_autorizacoes_antigas(agora_ref=None):
    """Apaga o registro de autorização de Open Finance revogado há mais de 2 anos.
    Nunca apaga autorização ainda ativa (revogado_em vazio): ela é a prova de um consentimento em vigor.
    Devolve quantos registros foram apagados."""
    limite = (agora_ref or agora()) - timedelta(days=PRAZO_GUARDA_AUTORIZACAO_DIAS)
    with conn() as c:
        cur = c.execute("DELETE FROM of_consentimentos WHERE revogado_em IS NOT NULL AND revogado_em < ?",
                        (iso(limite),))
        return cur.rowcount


def _migra_of_empresa(c):
    """Acrescenta of_vinculos.empresa_id em bancos antigos. Vínculos existentes ficam nulos (são da PF). Roda uma vez."""
    cols = {r["name"] for r in c.execute("PRAGMA table_info(of_vinculos)")}
    if cols and "empresa_id" not in cols:
        c.execute("ALTER TABLE of_vinculos ADD COLUMN empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE")


def _migra_cpf(c):
    """Acrescenta usuarios.cpf em bancos antigos. Vazio até o usuário informar. Roda uma vez só."""
    cols = {r["name"] for r in c.execute("PRAGMA table_info(usuarios)")}
    if "cpf" not in cols:
        c.execute("ALTER TABLE usuarios ADD COLUMN cpf TEXT NOT NULL DEFAULT ''")


def _migra_meses(c):
    """Orçamento por mês (opção escolhida pelo Anderson). Migra o banco antigo, sem perder dados:
    - receitas, categorias e despesas ganham a coluna mes (AAAA-MM);
    - o orçamento antigo (sem mês) passa a valer para o mês corrente;
    - receitas passa a ter uma linha por (usuario_id, mes);
    - a migração roda uma vez só: se a coluna mes já existe, não faz nada.
    Roda dentro da transação de init_db: se falhar, nada fica pela metade."""
    mes_atual = agora().strftime("%Y-%m")
    cols_cat = {r["name"] for r in c.execute("PRAGMA table_info(categorias)")}
    if "mes" in cols_cat:
        return  # já migrado
    # receitas: a chave primária passa a ser (usuario_id, mes); recria a tabela e copia a linha de cada conta
    c.execute("ALTER TABLE receitas RENAME TO receitas_antiga")
    c.execute("""CREATE TABLE receitas (
        usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
        mes TEXT NOT NULL,
        salario REAL NOT NULL DEFAULT 0,
        outras REAL NOT NULL DEFAULT 0,
        investimentos REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (usuario_id, mes))""")
    c.execute("""INSERT INTO receitas (usuario_id, mes, salario, outras, investimentos)
                 SELECT usuario_id, ?, salario, outras, investimentos FROM receitas_antiga""", (mes_atual,))
    c.execute("DROP TABLE receitas_antiga")
    # categorias e despesas: acrescenta mes; o que existe hoje vira o mês corrente
    c.execute("ALTER TABLE categorias ADD COLUMN mes TEXT NOT NULL DEFAULT ''")
    c.execute("UPDATE categorias SET mes=?", (mes_atual,))
    c.execute("ALTER TABLE despesas ADD COLUMN mes TEXT NOT NULL DEFAULT ''")
    c.execute("UPDATE despesas SET mes=?", (mes_atual,))
    c.execute("CREATE INDEX IF NOT EXISTS ix_cat_mes ON categorias(usuario_id, mes)")
    c.execute("CREATE INDEX IF NOT EXISTS ix_desp_mes ON despesas(usuario_id, mes)")


def _executa_script(c, script):
    """Executa vários comandos SQL dentro da transação atual (executescript confirmaria cada um sozinho)."""
    for cmd in script.split(";"):
        if cmd.strip():
            c.execute(cmd)


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    # sqlite3 controla a transação aqui: BEGIN explícito, COMMIT no fim, ROLLBACK em caso de erro.
    # Sem isso, uma falha no meio da migração deixaria o banco pela metade.
    c = sqlite3.connect(DB, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=OFF")
    try:
        c.execute("BEGIN IMMEDIATE")
        _init_db_tabelas(c)
        c.execute("COMMIT")
    except Exception:
        c.execute("ROLLBACK")
        raise
    finally:
        c.execute("PRAGMA foreign_keys=ON")
        c.close()


def _init_db_tabelas(c):
    _executa_script(c, """
        CREATE TABLE IF NOT EXISTS usuarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            nome TEXT NOT NULL,
            senha_hash TEXT NOT NULL,
            criado_em TEXT NOT NULL,
            aceite_lgpd_em TEXT NOT NULL,
            cpf TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS sessoes (
            token_hash TEXT PRIMARY KEY,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            expira_em TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS redefinicoes (
            token_hash TEXT PRIMARY KEY,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            expira_em TEXT NOT NULL,
            usado INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS tentativas (
            email TEXT PRIMARY KEY,
            falhas INTEGER NOT NULL DEFAULT 0,
            bloqueado_ate TEXT);
        CREATE TABLE IF NOT EXISTS receitas (
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            mes TEXT NOT NULL DEFAULT '',
            salario REAL NOT NULL DEFAULT 0,
            outras REAL NOT NULL DEFAULT 0,
            investimentos REAL NOT NULL DEFAULT 0,
            PRIMARY KEY (usuario_id, mes));
        CREATE TABLE IF NOT EXISTS categorias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            mes TEXT NOT NULL DEFAULT '',
            nome TEXT NOT NULL,
            pct REAL NOT NULL,
            ordem INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS despesas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            mes TEXT NOT NULL DEFAULT '',
            categoria_id INTEGER NOT NULL REFERENCES categorias(id) ON DELETE CASCADE,
            descricao TEXT NOT NULL,
            valor REAL NOT NULL,
            criado_em TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS alertas_enviados (
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            mes TEXT NOT NULL,
            tipo TEXT NOT NULL,
            enviado_em TEXT NOT NULL,
            PRIMARY KEY (usuario_id, mes, tipo));
        CREATE TABLE IF NOT EXISTS ultima_acao (
            usuario_id INTEGER PRIMARY KEY REFERENCES usuarios(id) ON DELETE CASCADE,
            tipo TEXT NOT NULL,
            dados TEXT NOT NULL,
            criado_em TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS ix_cat_user ON categorias(usuario_id);
        -- Open Finance (Belvo): consentimento do usuário e vínculo com o banco.
        -- Tudo some com a conta (LGPD): ON DELETE CASCADE em usuario_id.
        CREATE TABLE IF NOT EXISTS of_consentimentos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            escopo TEXT NOT NULL,
            finalidade TEXT NOT NULL,
            texto_versao TEXT NOT NULL,
            aceito_em TEXT NOT NULL,
            revogado_em TEXT);
        CREATE TABLE IF NOT EXISTS of_vinculos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE,
            link_id TEXT NOT NULL UNIQUE,
            instituicao TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT '',
            criado_em TEXT NOT NULL);
        -- pendência de conexão: guarda para qual conta/empresa a pessoa está conectando.
        -- Vale 30 min e é de uso único: o retorno da Belvo não confia em id que chega na URL.
        CREATE TABLE IF NOT EXISTS of_pendentes (
            token_hash TEXT PRIMARY KEY,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE,
            criado_em TEXT NOT NULL,
            expira_em TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS of_avisos (
            webhook_id TEXT PRIMARY KEY,
            recebido_em TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS ix_vinc_user ON of_vinculos(usuario_id);
        CREATE INDEX IF NOT EXISTS ix_cons_user ON of_consentimentos(usuario_id);
        CREATE INDEX IF NOT EXISTS ix_desp_cat ON despesas(categoria_id);
        CREATE TABLE IF NOT EXISTS empresas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            cnpj TEXT NOT NULL,
            razao_social TEXT NOT NULL,
            nome_fantasia TEXT NOT NULL DEFAULT '',
            uf TEXT NOT NULL DEFAULT '',
            municipio TEXT NOT NULL DEFAULT '',
            cnae TEXT NOT NULL DEFAULT '',
            cnae_descricao TEXT NOT NULL DEFAULT '',
            porte TEXT NOT NULL DEFAULT '',
            situacao TEXT NOT NULL DEFAULT '',
            segmento TEXT NOT NULL DEFAULT 'Serviços',
            regime TEXT NOT NULL DEFAULT 'presumido',
            receita_anual_informada REAL NOT NULL DEFAULT 0,
            lucro_real_informado REAL,
            base_credito_pis_cofins REAL,
            criado_em TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS ix_empresa_usuario ON empresas(usuario_id);
        CREATE TABLE IF NOT EXISTS pj_meses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE,
            mes TEXT NOT NULL,
            meta_faturamento REAL NOT NULL DEFAULT 0,
            faturamento_real REAL NOT NULL DEFAULT 0,
            UNIQUE(empresa_id, mes));
        CREATE TABLE IF NOT EXISTS pj_custos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE,
            mes TEXT NOT NULL,
            grupo TEXT NOT NULL,
            item TEXT NOT NULL,
            valor REAL NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS ix_pj_custos_usuario ON pj_custos(usuario_id, mes);
        CREATE TABLE IF NOT EXISTS pj_pct (
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            empresa_id INTEGER REFERENCES empresas(id) ON DELETE CASCADE,
            chave TEXT NOT NULL,
            pct REAL NOT NULL,
            PRIMARY KEY (empresa_id, chave));
        """)
    _migra_empresas(c)
    _migra_meses(c)
    _migra_cpf(c)
    _migra_of_empresa(c)
    c.execute("CREATE INDEX IF NOT EXISTS ix_pj_custos ON pj_custos(empresa_id, mes)")


def criar_orcamento_inicial(c, uid):
    """Orçamento do mês corrente, criado no cadastro: receita zerada e as categorias padrão."""
    mes = mes_corrente()
    c.execute("INSERT INTO receitas (usuario_id, mes) VALUES (?,?)", (uid, mes))
    for i, (nome, pct) in enumerate(DEFAULT_CATS):
        c.execute("INSERT INTO categorias (usuario_id, mes, nome, pct, ordem) VALUES (?,?,?,?,?)",
                  (uid, mes, nome, pct, i))


def fazer_backup():
    """Cópia do banco inteiro em backups/, mantendo os 20 mais recentes."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    nome = os.path.join(BACKUP_DIR, f"arkus_financas_{agora():%Y%m%d_%H%M%S_%f}.db")
    src = sqlite3.connect(DB)
    dst = sqlite3.connect(nome)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    antigos = sorted(f for f in os.listdir(BACKUP_DIR) if f.endswith(".db"))
    for f in antigos[:-BACKUPS_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, f))
    return os.path.basename(nome)


# ---------- senhas ----------
def hash_senha(s):
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(s.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${h.hex()}"


def confere_senha(s, guardado):
    try:
        _, salt_hex, h_hex = guardado.split("$")
        h = hashlib.scrypt(s.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2 ** 14, r=8, p=1, dklen=32)
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(h.hex(), h_hex)


# usado quando o e-mail não existe, para o tempo de resposta não revelar cadastros
_HASH_FICTICIO = hash_senha("ficticia-" + secrets.token_hex(8))


def senha_valida(s):
    if not isinstance(s, str) or len(s) < 8:
        raise ValueError("A senha precisa ter pelo menos 8 caracteres")
    if len(s) > 128:
        raise ValueError("A senha é longa demais (máximo 128 caracteres)")
    if not re.search(r"[^\W\d_]", s):
        raise ValueError("A senha precisa ter pelo menos uma letra")
    if not re.search(r"\d", s):
        raise ValueError("A senha precisa ter pelo menos um número")
    if not re.search(r"[^\w\s]|_", s):
        raise ValueError("A senha precisa ter pelo menos um símbolo (ex.: @ # ! ?)")
    return s


# ---------- validação de entrada (texto onde deveria ser número nunca quebra) ----------
def money(v, campo, minimo=0.0, maximo=1e10):
    if isinstance(v, bool):
        raise ValueError(f"{campo}: valor inválido")
    if isinstance(v, (int, float)):
        x = float(v)
    else:
        s = str(v if v is not None else "").strip().replace("R$", "").replace(" ", "")
        if s == "":
            s = "0"
        if "," in s:  # formato brasileiro: 1.234,56
            s = s.replace(".", "").replace(",", ".")
        elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", s):  # milhares sem centavos: 8.000
            s = s.replace(".", "")
        try:
            x = float(s)
        except ValueError:
            raise ValueError(f"{campo}: digite apenas números, ex.: 1.234,56")
    if not math.isfinite(x) or x < minimo or x > maximo:
        raise ValueError(f"{campo}: valor fora do intervalo permitido")
    return round(x, 2)


def txt(v, campo, maxlen):
    s = re.sub(r"[\x00-\x1f]+", " ", str(v if v is not None else ""))
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        raise ValueError(f"{campo}: não pode ficar vazio")
    if len(s) > maxlen:
        raise ValueError(f"{campo}: máximo de {maxlen} caracteres")
    return s


def email_valido(v):
    e = txt(v, "E-mail", 120).lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e):
        raise ValueError("E-mail inválido")
    return e


def inteiro(v, campo):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{campo}: identificador inválido")


def texto_de(d, chave):
    v = d.get(chave)
    return v if isinstance(v, str) else ""


# ---------- sessões, bloqueio de tentativas e e-mail ----------
def _h(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def criar_sessao(c, uid):
    token = secrets.token_urlsafe(32)
    c.execute("INSERT INTO sessoes (token_hash, usuario_id, expira_em) VALUES (?,?,?)",
              (_h(token), uid, iso(agora() + timedelta(hours=SESSAO_HORAS))))
    return token


def usuario_da_sessao(token):
    if not token:
        return None
    with conn() as c:
        r = c.execute("SELECT usuario_id FROM sessoes WHERE token_hash=? AND expira_em>?",
                      (_h(token), iso(agora()))).fetchone()
    return r["usuario_id"] if r else None


def cookie_sessao(token, apagar=False):
    valor = "" if apagar else token
    idade = 0 if apagar else SESSAO_HORAS * 3600
    partes = [f"arkus_sid={valor}", "Path=/", "HttpOnly", "SameSite=Strict", f"Max-Age={idade}"]
    if COOKIE_SECURE:
        partes.append("Secure")
    return "; ".join(partes)


def _bloqueado(c, email):
    r = c.execute("SELECT bloqueado_ate FROM tentativas WHERE email=?", (email,)).fetchone()
    return bool(r and r["bloqueado_ate"] and r["bloqueado_ate"] > iso(agora()))


def _registra_falha(c, email):
    r = c.execute("SELECT falhas FROM tentativas WHERE email=?", (email,)).fetchone()
    n = (r["falhas"] if r else 0) + 1
    bloq = None
    if n >= TENTATIVAS_MAX:
        bloq, n = iso(agora() + timedelta(minutes=BLOQUEIO_MINUTOS)), 0
    c.execute("INSERT INTO tentativas (email, falhas, bloqueado_ate) VALUES (?,?,?) "
              "ON CONFLICT(email) DO UPDATE SET falhas=excluded.falhas, bloqueado_ate=excluded.bloqueado_ate",
              (email, n, bloq))


def enviar_email(destino, assunto, corpo):
    """Resend (API HTTPS) se RESEND_API_KEY existir; SMTP se ARKUS_SMTP_HOST; senão grava em outbox/."""
    if RESEND_KEY:
        return _enviar_resend(destino, assunto, corpo)
    host = os.environ.get("ARKUS_SMTP_HOST")
    if not host:
        os.makedirs(OUTBOX_DIR, exist_ok=True)
        seguro = re.sub(r"[^a-z0-9]", "_", destino.lower())
        arq = os.path.join(OUTBOX_DIR, f"{agora():%Y%m%d_%H%M%S_%f}_{seguro}.txt")
        with open(arq, "w", encoding="utf-8") as f:
            f.write(f"Para: {destino}\nAssunto: {assunto}\n\n{corpo}\n")
        return "outbox"
    msg = EmailMessage()
    msg["From"] = os.environ.get("ARKUS_SMTP_FROM", "no-reply@arkus.local")
    msg["To"] = destino
    msg["Subject"] = assunto
    msg.set_content(corpo)
    with smtplib.SMTP(host, int(os.environ.get("ARKUS_SMTP_PORT", "587")), timeout=20) as s:
        s.starttls(context=ssl.create_default_context())
        usuario = os.environ.get("ARKUS_SMTP_USER")
        if usuario:
            s.login(usuario, os.environ.get("ARKUS_SMTP_PASSWORD", ""))
        s.send_message(msg)
    return "smtp"


def _enviar_resend(destino, assunto, corpo):
    """Envio pela API do Resend (HTTPS, porta 443): funciona no plano gratuito do Render."""
    import urllib.request
    dados = {"from": RESEND_FROM, "to": [destino], "subject": assunto, "text": corpo}
    if RESEND_REPLY_TO:
        dados["reply_to"] = RESEND_REPLY_TO
    payload = json.dumps(dados).encode("utf-8")
    req = urllib.request.Request("https://api.resend.com/emails", data=payload, method="POST",
                                 headers={"Authorization": f"Bearer {RESEND_KEY}",
                                          "Content-Type": "application/json",
                                          "User-Agent": "arkus-financas/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as f:
            f.read()
        return "resend"
    except Exception as e:
        # Não expõe a chave nem o destinatário no log.
        print(f"AVISO: falha ao enviar e-mail pelo Resend ({type(e).__name__}).")
        return "falhou"


# ---------- regra de negócio: soma zero (só lê dados do próprio usuário) ----------
def mes_corrente():
    return agora().strftime("%Y-%m")


def mes_do(d):
    """Mês da requisição: vem no corpo ou na URL (?mes=). Sem mês, é o corrente. Valida o formato."""
    m = d.get("mes")
    if m in (None, ""):
        return mes_corrente()
    s = str(m).strip()
    if not re.fullmatch(r"\d{4}-\d{2}", s) or not (1 <= int(s[5:7]) <= 12) or not (2000 <= int(s[:4]) <= 2100):
        raise ValueError("Mês inválido: use o formato AAAA-MM")
    return s


def _receita(c, uid, mes=None):
    """Receita do mês. Sem mês, é o mês corrente. Mês sem registro vira zero (não aparece erro)."""
    mes = mes or mes_corrente()
    r = c.execute("SELECT salario, outras, investimentos FROM receitas WHERE usuario_id=? AND mes=?",
                  (uid, mes)).fetchone()
    if r is None:
        return {"salario": 0.0, "outras": 0.0, "investimentos": 0.0}
    return dict(r)


def estado(uid, mes=None):
    """Orçamento de um mês. Categorias e lançamentos são só os daquele mês."""
    mes = mes or mes_corrente()
    with conn() as c:
        r = _receita(c, uid, mes)
        cats = []
        for row in c.execute("SELECT id, nome, pct FROM categorias WHERE usuario_id=? AND mes=? ORDER BY ordem, id",
                             (uid, mes)):
            ds = [dict(x) for x in c.execute(
                "SELECT id, descricao, valor, criado_em FROM despesas WHERE categoria_id=? AND usuario_id=? AND mes=? ORDER BY id",
                (row["id"], uid, mes))]
            cats.append({"id": row["id"], "nome": row["nome"], "pct": row["pct"], "despesas": ds})

    # Investimentos não entram na distribuição do orçamento (regra do PROMPT 3).
    receita = round(r["salario"] + r["outras"], 2)
    real_total = 0.0
    for k in cats:
        k["real"] = round(sum(x["valor"] for x in k["despesas"]), 2)
        k["sugerido"] = round(receita * k["pct"] / 100, 2)
        k["diferenca"] = round(k["sugerido"] - k["real"], 2)
        real_total += k["real"]
    real_total = round(real_total, 2)
    saldo = round(receita - real_total, 2)
    pct_total = round(sum(k["pct"] for k in cats), 2)
    # Percentual que não foi distribuído a nenhuma categoria (quando a soma é menor que 100%).
    # Esse valor é dinheiro do mês sem destino: aparece em vez de sumir.
    nao_distribuido = round(receita * (100 - pct_total) / 100, 2)

    reserva = next((k for k in cats if "reserva" in k["nome"].lower()), None)
    falta = 0.0
    if reserva:
        falta = max(0.0, round(receita * reserva["pct"] / 100 - reserva["real"], 2))
    aplicar = round(min(max(saldo, 0.0), falta), 2)
    sobra_investir = round(max(saldo, 0.0) - aplicar, 2)
    status = "deficit" if saldo < 0 else ("sobra" if saldo > 0 else "zerado")

    return {
        "mes": mes,
        "receitas": {"salario": r["salario"], "outras": r["outras"], "investimentos": r["investimentos"]},
        "categorias": cats,
        "resumo": {
            "receita": receita,
            "real_total": real_total,
            "saldo": saldo,
            "status": status,
            "pct_total": pct_total,
            "nao_distribuido": nao_distribuido,
            "reserva_id": reserva["id"] if reserva else None,
            "reserva_falta": falta,
            "aplicar_reserva": aplicar,
            "sobra_investir": sobra_investir,
        },
    }



# ---------- Rodada 3: indicador, alertas por regra e check-in ----------
def indicador(s):
    """Dinheiro livre no mês: receita - realizado - reserva. A reserva é a parte que vai para a meta da reserva,
    não para o uso do mês; por isso sai antes do 'livre'."""
    r = s["resumo"]
    reserva_real = 0.0
    if r["reserva_id"] is not None:
        res = next((c for c in s["categorias"] if c["id"] == r["reserva_id"]), None)
        reserva_real = res["real"] if res else 0.0
    cats_sem_reserva_real = r["real_total"] - reserva_real
    livre = round(r["receita"] - cats_sem_reserva_real - reserva_real, 2)
    if r["receita"] <= 0:
        status = "sem_receita"
    elif livre < 0:
        status = "negativo"
    elif livre <= r["receita"] * 0.05:
        status = "apertado"
    else:
        status = "folga"
    return {"livre": livre, "status": status, "receita": r["receita"], "real_total": r["real_total"]}


def alertas_regra(s):
    """Regras verificáveis a partir do próprio orçamento. Cada uma tem um tipo fixo, usado para não repetir o aviso.
    Os textos saem daqui; a tela e o e-mail usam a mesma lista."""
    r = s["resumo"]
    out = []
    if r["receita"] <= 0:
        out.append({"tipo": "sem_receita", "nivel": "aviso",
                    "titulo": "Receita do mês ainda não lançada",
                    "texto": "Lance o salário ou outras rendas para o planejamento ter base de cálculo."})
        return out
    for c in s["categorias"]:
        if c["id"] == r["reserva_id"] or c["sugerido"] <= 0:
            continue
        uso = c["real"] / c["sugerido"] * 100
        if uso > 100:
            out.append({"tipo": f"estourou:{c['id']}", "nivel": "ruim",
                        "titulo": f"{c['nome']} estourou o previsto",
                        "texto": f"Gasto de {fmt_br(c['real'])} para um previsto de {fmt_br(c['sugerido'])} ({uso:.0f}% do previsto)."})
        elif uso >= 80:
            out.append({"tipo": f"perto:{c['id']}", "nivel": "aviso",
                        "titulo": f"{c['nome']} perto do limite",
                        "texto": f"{uso:.0f}% do sugerido já foi usado ({fmt_br(c['real'])} de {fmt_br(c['sugerido'])})."})
    if r["reserva_id"] is not None:
        res = next((c for c in s["categorias"] if c["id"] == r["reserva_id"]), None)
        if res and res["sugerido"] > 0 and res["real"] < res["sugerido"] * 0.5:
            out.append({"tipo": "reserva_baixa", "nivel": "aviso",
                        "titulo": "Reserva de emergência abaixo da metade da meta",
                        "texto": f"Está em {fmt_br(res['real'])} de {fmt_br(res['sugerido'])} previstos para o mês."})
    if r["status"] == "deficit":
        out.append({"tipo": "deficit", "nivel": "ruim",
                    "titulo": "Despesas acima da receita",
                    "texto": f"O mês fecha {fmt_br(-r['saldo'])} no vermelho. Reduza uma categoria acima da meta."})
    return out


def fmt_br(v):
    return "R$ " + f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def check_in(s):
    """Resumo para o check-in: indicador, alertas e próximos passos. Não grava nada."""
    ind = indicador(s)
    al = alertas_regra(s)
    passos = []
    if ind["status"] == "sem_receita":
        passos.append("Lance a receita do mês.")
    elif ind["status"] == "negativo":
        passos.append("Reduza uma categoria acima da meta até o dinheiro livre voltar a positivo.")
    elif ind["status"] == "apertado":
        passos.append("Folga pequena: confira os lançamentos da semana antes que o mês feche.")
    for a in al:
        if a["tipo"].startswith("estourou:"):
            passos.append(f"{a['titulo']}: veja se dá para cortar o restante do mês nessa categoria.")
        elif a["tipo"].startswith("perto:"):
            passos.append(f"{a['titulo']}: segure os próximos gastos dessa categoria.")
        elif a["tipo"] == "reserva_baixa":
            passos.append("Reserva abaixo da metade: use a sobra do próximo mês para ela.")
        elif a["tipo"] == "deficit":
            passos.append("Mês no vermelho: reduza a categoria que mais estourou antes de lançar novas despesas.")
    if not al and ind["status"] in ("folga", "apertado"):
        passos.append("Nenhum alerta. Continue lançando as despesas à medida que acontecerem.")
    return {"indicador": ind, "alertas": al, "passos": passos}


def disparar_alertas(uid):
    """Envio em segundo plano, depois de uma mudança no orçamento. Não atrasa a resposta da tela e
    nunca derruba a requisição: se falhar, o próximo pedido tenta de novo."""
    import threading

    def _run():
        try:
            with conn() as c:
                u = c.execute("SELECT nome, email FROM usuarios WHERE id=?", (uid,)).fetchone()
            if u is None:
                return
            enviar_alertas_do_mes(uid, u["email"], u["nome"], estado(uid), agora().strftime("%Y-%m"))
        except Exception as e:
            print(f"AVISO: falha ao avaliar alertas ({type(e).__name__}).")

    threading.Thread(target=_run, daemon=True).start()


_TRAVAS_ALERTA = {}
_TRAVAS_ALERTA_MESTRE = __import__("threading").Lock()


def _trava_da_conta(uid):
    """Uma trava por conta: os disparos de alerta da mesma conta não rodam ao mesmo tempo."""
    with _TRAVAS_ALERTA_MESTRE:
        return _TRAVAS_ALERTA.setdefault(uid, __import__("threading").Lock())


def enviar_alertas_do_mes(uid, email, nome, s, mes):
    """Envia por e-mail cada alerta novo do mês, uma única vez por tipo. Falha de envio não quebra a tela.
    A releitura dos já enviados fica dentro da trava da conta: sem isso, dois disparos ao mesmo tempo
    liam a lista antes de o outro gravar e mandavam o mesmo alerta duas vezes."""
    with _trava_da_conta(uid):
        with conn() as c:
            ja = {r["tipo"] for r in c.execute(
                "SELECT tipo FROM alertas_enviados WHERE usuario_id=? AND mes=?", (uid, mes))}
        novos = [a for a in alertas_regra(s) if a["tipo"] not in ja and a["tipo"] != "sem_receita"]
        if not novos:
            return 0
        corpo = (f"Olá, {nome}.\n\nAlertas do seu orçamento em {mes}:\n\n" +
                 "\n".join(f"- {a['titulo']}: {a['texto']}" for a in novos) +
                 f"\n\nVer no app: {PUBLIC_URL}\n\nEste aviso chega uma vez por alerta e por mês.")
        res = enviar_email(email, f"ARKUS-Finanças: {len(novos)} alerta(s) do seu orçamento", corpo)
        if res in ("falhou",):
            return 0  # não marca como enviado: tenta de novo na próxima vez
        with conn() as c:
            for a in novos:
                c.execute("INSERT OR IGNORE INTO alertas_enviados (usuario_id, mes, tipo, enviado_em) VALUES (?,?,?,?)",
                          (uid, mes, a["tipo"], iso(agora())))
        return len(novos)


# ---------- desfazer: guarda só a última ação de lançamento de cada conta ----------
def registrar_acao(c, uid, tipo, antes, depois):
    """Guarda o estado antes e depois da última ação de lançamento. Só a última fica: desfazer não é uma pilha."""
    c.execute("INSERT INTO ultima_acao (usuario_id, tipo, dados, criado_em) VALUES (?,?,?,?) "
              "ON CONFLICT(usuario_id) DO UPDATE SET tipo=excluded.tipo, dados=excluded.dados, criado_em=excluded.criado_em",
              (uid, tipo, json.dumps({"antes": antes, "depois": depois}, ensure_ascii=False), iso(agora())))


# ---------- rotas ----------
ROUTES = []


def rota(metodo, padrao, publica=False):
    def deco(fn):
        ROUTES.append((metodo, re.compile("^" + padrao + "$"), fn, publica))
        return fn
    return deco


# -- conta --
@rota("POST", r"/api/cadastro", publica=True)
def _cadastro(d, uid):
    nome = txt(d.get("nome"), "Nome", 80)
    email = email_valido(d.get("email"))
    senha = senha_valida(d.get("senha"))
    if d.get("senha") != d.get("confirma"):
        raise ValueError("As senhas não coincidem")
    if d.get("aceite") is not True:
        raise ValueError("Para criar a conta, leia e aceite os termos e a LGPD")
    cpf = so_digitos(d.get("cpf"))
    if not cpf_valido(cpf):
        raise ValueError("Informe um CPF válido (11 números).")
    with conn() as c:
        if c.execute("SELECT 1 FROM usuarios WHERE email=?", (email,)).fetchone():
            raise ValueError("Este e-mail já está cadastrado")
        ts = iso(agora())
        cur = c.execute("INSERT INTO usuarios (email, nome, senha_hash, criado_em, aceite_lgpd_em, cpf) VALUES (?,?,?,?,?,?)",
                        (email, nome, hash_senha(senha), ts, ts, cpf))
        criar_orcamento_inicial(c, cur.lastrowid)
    return 201, {"ok": True}


@rota("POST", r"/api/login", publica=True)
def _login(d, uid):
    email = email_valido(d.get("email"))
    senha = texto_de(d, "senha")
    # Exceções saem do bloco com conn() de propósito: conn() faz rollback em qualquer erro,
    # e a falha precisa ficar gravada. Por isso a decisão é tomada dentro e o erro, fora.
    ok, u, bloqueado = False, None, False
    with conn() as c:
        if _bloqueado(c, email):
            bloqueado = True
        else:
            u = c.execute("SELECT id, nome, senha_hash FROM usuarios WHERE email=?", (email,)).fetchone()
            ok = confere_senha(senha, u["senha_hash"] if u else _HASH_FICTICIO) and u is not None
            if ok:
                c.execute("DELETE FROM tentativas WHERE email=?", (email,))
                c.execute("DELETE FROM sessoes WHERE expira_em<=?", (iso(agora()),))
                token = criar_sessao(c, u["id"])
            else:
                _registra_falha(c, email)
    if bloqueado:
        raise Bloqueio(f"Muitas tentativas. Aguarde {BLOQUEIO_MINUTOS} minutos ou use 'Esqueci a senha'.")
    if not ok:
        raise PermissionError("E-mail ou senha incorretos")
    return 200, {"nome": u["nome"]}, {"Set-Cookie": cookie_sessao(token)}


@rota("POST", r"/api/sair", publica=True)
def _sair(d, uid):
    token = texto_de(d, "_token")
    with conn() as c:
        c.execute("DELETE FROM sessoes WHERE token_hash=?", (_h(token),))
    return 200, {"ok": True}, {"Set-Cookie": cookie_sessao("", apagar=True)}


@rota("GET", r"/api/eu")
def _eu(d, uid):
    with conn() as c:
        u = c.execute("SELECT nome, email FROM usuarios WHERE id=?", (uid,)).fetchone()
    return 200, dict(u)


@rota("POST", r"/api/esqueci", publica=True)
def _esqueci(d, uid):
    email = email_valido(d.get("email"))
    with conn() as c:
        u = c.execute("SELECT id, nome FROM usuarios WHERE email=?", (email,)).fetchone()
        if u:
            t = secrets.token_urlsafe(32)
            c.execute("INSERT INTO redefinicoes (token_hash, usuario_id, expira_em, usado) VALUES (?,?,?,0)",
                      (_h(t), u["id"], iso(agora() + timedelta(minutes=RESET_MINUTOS))))
    if u:
        enviar_email(email, "ARKUS-Finanças: redefinir sua senha",
                     f"Olá, {u['nome']}.\n\nPara criar uma nova senha, abra o link em até {RESET_MINUTOS} minutos:\n"
                     f"{PUBLIC_URL}/?redefinir={t}\n\nSe não foi você, ignore esta mensagem.")
    # Mesma resposta exista ou não o e-mail (não revela cadastros).
    if not EMAIL_CONFIGURADO:
        # Sem serviço de e-mail, a mensagem fica só em outbox/ e não chega à pessoa.
        print("AVISO: nenhum serviço de e-mail configurado; o e-mail de redefinição foi gravado em outbox/.")
    return 200, {"ok": True, "mensagem": "Se este e-mail estiver cadastrado, enviaremos as instruções em instantes."}


@rota("POST", r"/api/redefinir", publica=True)
def _redefinir(d, uid):
    t = texto_de(d, "token")
    senha = senha_valida(d.get("senha"))
    if d.get("senha") != d.get("confirma"):
        raise ValueError("As senhas não coincidem")
    with conn() as c:
        r = c.execute("SELECT usuario_id FROM redefinicoes WHERE token_hash=? AND usado=0 AND expira_em>?",
                      (_h(t), iso(agora()))).fetchone()
        if not r:
            raise ValueError("Link inválido ou expirado. Peça um novo na tela de entrada.")
        c.execute("UPDATE usuarios SET senha_hash=? WHERE id=?", (hash_senha(senha), r["usuario_id"]))
        c.execute("UPDATE redefinicoes SET usado=1 WHERE token_hash=?", (_h(t),))
        c.execute("DELETE FROM sessoes WHERE usuario_id=?", (r["usuario_id"],))
        c.execute("DELETE FROM tentativas WHERE email=(SELECT email FROM usuarios WHERE id=?)", (r["usuario_id"],))
    return 200, {"ok": True}


@rota("POST", r"/api/senha")
def _alterar_senha(d, uid):
    atual = texto_de(d, "atual")
    nova = senha_valida(d.get("nova"))
    if d.get("nova") != d.get("confirma"):
        raise ValueError("As senhas não coincidem")
    with conn() as c:
        u = c.execute("SELECT senha_hash FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not confere_senha(atual, u["senha_hash"]):
            raise ValueError("A senha atual não confere")
        c.execute("UPDATE usuarios SET senha_hash=? WHERE id=?", (hash_senha(nova), uid))
        c.execute("DELETE FROM sessoes WHERE usuario_id=? AND token_hash!=?", (uid, _h(texto_de(d, "_token"))))
    return 200, {"ok": True}


@rota("POST", r"/api/conta/excluir")
def _excluir_conta(d, uid):
    senha = texto_de(d, "senha")
    with conn() as c:
        u = c.execute("SELECT senha_hash FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not confere_senha(senha, u["senha_hash"]):
            raise ValueError("Senha incorreta. Nada foi excluído.")
        # A cascata apaga sessões, orçamento e todos os lançamentos do usuário.
        c.execute("DELETE FROM usuarios WHERE id=?", (uid,))
    return 200, {"ok": True}, {"Set-Cookie": cookie_sessao("", apagar=True)}


TEXTO_CONSENTIMENTO_VERSAO = "v1"
TEXTO_CONSENTIMENTO = ("Autorizo o ARKUS-Finanças a ler, junto à instituição financeira que eu escolher, "
                       "os dados de contas, saldos, lançamentos e titularidade dos últimos 12 meses, "
                       "para organizar meu orçamento. Posso revogar esta autorização a qualquer momento "
                       "pelo próprio ARKUS-Finanças.")


def _url_publica(caminho):
    return PUBLIC_URL + caminho


@rota("GET", r"/api/of/consentimento")
def _of_consentimento_get(d, uid):
    """Texto que o usuário lê antes de marcar a caixa, e se ele já consentiu."""
    with conn() as c:
        ativo = c.execute("SELECT aceito_em FROM of_consentimentos WHERE usuario_id=? AND revogado_em IS NULL "
                          "ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
    return 200, {"versao": TEXTO_CONSENTIMENTO_VERSAO, "texto": TEXTO_CONSENTIMENTO,
                 "ativo": bool(ativo), "aceito_em": ativo["aceito_em"] if ativo else None}


@rota("POST", r"/api/of/consentimento")
def _of_consentimento_post(d, uid):
    """Registra o aceite (caixa marcada pelo usuário). Não é possível aceitar em nome de outro."""
    if str(d.get("aceito", "")).lower() not in ("true", "1", "sim"):
        raise ValueError("Marque a caixa de autorização para conectar o banco.")
    with conn() as c:
        ativo = c.execute("SELECT 1 FROM of_consentimentos WHERE usuario_id=? AND revogado_em IS NULL",
                          (uid,)).fetchone()
        if not ativo:
            c.execute("INSERT INTO of_consentimentos (usuario_id, escopo, finalidade, texto_versao, aceito_em) "
                      "VALUES (?,?,?,?,?)", (uid, "contas,saldos,lancamentos,titularidade", "orçamento",
                                            TEXTO_CONSENTIMENTO_VERSAO, iso(agora())))
    return 201, {"ativo": True}


@rota("POST", r"/api/of/revogar")
def _of_revogar(d, uid):
    """Revoga o consentimento. Não apaga a prova do aceite: marca a data da revogação."""
    with conn() as c:
        c.execute("UPDATE of_consentimentos SET revogado_em=? WHERE usuario_id=? AND revogado_em IS NULL",
                  (iso(agora()), uid))
    return 200, {"ativo": False}


@rota("POST", r"/api/of/conectar")
def _of_conectar(d, uid):
    """Gera o link do widget da Belvo. Só com consentimento ativo e com a Belvo configurada."""
    import belvo_motor as bm
    # 1) o que o usuário precisa corrigir vem primeiro: consentimento e CPF
    with conn() as c:
        ativo = c.execute("SELECT 1 FROM of_consentimentos WHERE usuario_id=? AND revogado_em IS NULL",
                          (uid,)).fetchone()
        if not ativo:
            return 403, {"erro": "Autorize a conexão antes de conectar o banco."}
        u = c.execute("SELECT nome FROM usuarios WHERE id=?", (uid,)).fetchone()
    with conn() as c:
        cpf_guardado = (c.execute("SELECT cpf FROM usuarios WHERE id=?", (uid,)).fetchone() or {"cpf": ""})["cpf"]
    cpf = cpf_guardado or so_digitos(d.get("cpf"))
    if not cpf_valido(cpf):
        return 400, {"erro": "Informe o CPF do titular da conta bancária (11 números)."}
    if not cpf_guardado:  # conta antiga, sem CPF: guarda agora, depois de validar
        with conn() as c:
            c.execute("UPDATE usuarios SET cpf=? WHERE id=? AND cpf=''", (cpf, uid))
    # 2) só depois, a configuração do servidor (questão nossa, não do usuário)
    cfg = bm.configuracao()
    if not cfg["configurada"]:
        return 503, {"erro": "Conexão bancária indisponível no momento."}
    # 3) PJ: a empresa precisa ser desta conta; o CNPJ é o dela (a Belvo exige CPF + CNPJ do mesmo acesso)
    eid = _eid(d) if d.get("empresa_id") not in (None, "") else None
    cnpj_empresa = None
    if eid is not None:
        with conn() as c:
            emp = _empresa(c, uid, eid)
        if emp is None:
            return 404, {"erro": "Empresa não encontrada nesta conta."}
        cnpj_empresa = emp["cnpj"]
        if not cpf_valido(cpf):
            return 400, {"erro": "Informe o CPF do titular da conta bancária (11 números)."}
    # pendência de uso único: o retorno só vincula o que esta pessoa pediu, na empresa escolhida
    token_pend = secrets.token_urlsafe(32)
    with conn() as c:
        c.execute("INSERT INTO of_pendentes (token_hash, usuario_id, empresa_id, criado_em, expira_em) VALUES (?,?,?,?,?)",
                  (_h(token_pend), uid, eid, iso(agora()), iso(agora() + timedelta(minutes=30))))
    # external_id: identificador interno, sem dados pessoais (a Belvo não aceita PII aqui)
    external_id = f"arkus-{uid}" + (f"-e{eid}" if eid is not None else "")
    try:
        token = bm.gera_token_widget(cfg, cpf, u["nome"],
                                     _url_publica("/of/retorno?status=sucesso&p=" + token_pend),
                                     _url_publica("/of/retorno?status=saida&p=" + token_pend),
                                     _url_publica("/of/retorno?status=erro&p=" + token_pend),
                                     _url_publica("/termos"),
                                     cnpj=cnpj_empresa, nome_empresa=(emp["razao_social"] if eid is not None else None))
    except bm.BelvoErro as e:
        return 502, {"erro": "A instituição não respondeu agora. Tente de novo em instantes."}
    return 200, {"url": bm.url_widget(token, external_id)}


def _of_link_valido(link):
    """O identificador do vínculo vem da Belvo: UUID, nunca texto livre."""
    return bool(re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", str(link or "")))


def _of_destino(status):
    return {"sucesso": "/?of=conectado", "saida": "/?of=saida"}.get(status, "/?of=erro")


@rota("GET", r"/of/retorno", publica=True)
def _of_retorno(d, uid):
    """A Belvo devolve a pessoa aqui com ?status=sucesso|saida|erro e, no sucesso, ?link=<uuid>.
    Só vincula se a pessoa tem sessão aberta, e grava o vínculo para ESSA conta (não para outra)."""
    status = str(d.get("status", ""))
    dono_sessao = usuario_da_sessao(d.get("__sid")) if d.get("__sid") else None
    if status == "sucesso":
        link = str(d.get("link", ""))
        if not _of_link_valido(link):
            return 302, {"ok": False}, {"Location": "/?of=erro"}
        if dono_sessao is None:
            # sem sessão: não vincula ninguém; a pessoa entra de novo
            return 302, {"ok": False}, {"Location": "/?of=entrar"}
        # a pendência define a conta e a empresa; ela é de uso único e vale 30 minutos
        ph = _h(str(d.get("p", "")))
        with conn() as c:
            pend = c.execute("SELECT usuario_id, empresa_id, expira_em FROM of_pendentes WHERE token_hash=?",
                             (ph,)).fetchone()
            if pend is None or pend["usuario_id"] != dono_sessao or pend["expira_em"] <= iso(agora()):
                return 302, {"ok": False}, {"Location": "/?of=erro"}
            c.execute("DELETE FROM of_pendentes WHERE token_hash=?", (ph,))
            c.execute("INSERT OR IGNORE INTO of_vinculos (usuario_id, empresa_id, link_id, instituicao, status, criado_em) "
                      "VALUES (?,?,?,?,?,?)", (dono_sessao, pend["empresa_id"], link,
                                              str(d.get("institution", ""))[:60], "recebido", iso(agora())))
    return 302, {"ok": True}, {"Location": _of_destino(status)}


@rota("POST", r"/api/of/aviso", publica=True)
def _of_aviso(d, uid):
    """Avisos da Belvo (webhook). A Belvo não assina: a única prova é o cabeçalho Authorization fixo.
    Sem segredo configurado, recusa tudo. Idempotente pelo webhook_id: aviso repetido não processa de novo."""
    import belvo_motor as bm
    segredo = bm.le_segredo("BELVO_AVISO_AUTORIZACAO")
    if not bm.aviso_autorizado(str(d.get("__authorization", "")), segredo):
        return 401, {"erro": "não autorizado"}
    webhook_id = str(d.get("webhook_id", ""))
    link_id = str(d.get("link_id", ""))
    if not webhook_id or len(webhook_id) > 80:
        return 400, {"erro": "aviso sem identificador"}
    with conn() as c:
        if c.execute("SELECT 1 FROM of_avisos WHERE webhook_id=?", (webhook_id,)).fetchone():
            return 200, {"ok": True, "repetido": True}
        c.execute("INSERT INTO of_avisos (webhook_id, recebido_em) VALUES (?,?)", (webhook_id, iso(agora())))
        vinc = c.execute("SELECT usuario_id FROM of_vinculos WHERE link_id=?", (link_id,)).fetchone()
    return 200, {"ok": True, "vinculo_conhecido": bool(vinc)}


@rota("GET", r"/api/exportar")
def _exportar(d, uid):
    with conn() as c:
        u = c.execute("SELECT nome, email, cpf FROM usuarios WHERE id=?", (uid,)).fetchone()
        # um bloco por mês: receita, categorias e lançamentos de cada mês, sem misturar meses
        meses_ex = [m["mes"] for m in c.execute(
            "SELECT DISTINCT mes FROM (SELECT mes FROM receitas WHERE usuario_id=? UNION SELECT mes FROM categorias WHERE usuario_id=?) ORDER BY mes",
            (uid, uid))]
        orcamento_mes = []
        for m in meses_ex:
            r = _receita(c, uid, m)
            cats = []
            for row in c.execute("SELECT id, nome, pct FROM categorias WHERE usuario_id=? AND mes=? ORDER BY ordem, id",
                                 (uid, m)):
