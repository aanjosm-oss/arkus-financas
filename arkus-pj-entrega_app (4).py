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
            aceite_lgpd_em TEXT NOT NULL);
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
            usuario_id INTEGER PRIMARY KEY REFERENCES usuarios(id) ON DELETE CASCADE,
            salario REAL NOT NULL DEFAULT 0,
            outras REAL NOT NULL DEFAULT 0,
            investimentos REAL NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS categorias (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            nome TEXT NOT NULL,
            pct REAL NOT NULL,
            ordem INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS despesas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario_id INTEGER NOT NULL REFERENCES usuarios(id) ON DELETE CASCADE,
            categoria_id INTEGER NOT NULL REFERENCES categorias(id) ON DELETE CASCADE,
            descricao TEXT NOT NULL,
            valor REAL NOT NULL,
            criado_em TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS ix_cat_user ON categorias(usuario_id);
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
    c.execute("CREATE INDEX IF NOT EXISTS ix_pj_custos ON pj_custos(empresa_id, mes)")


def criar_orcamento_inicial(c, uid):
    c.execute("INSERT INTO receitas (usuario_id) VALUES (?)", (uid,))
    for i, (nome, pct) in enumerate(DEFAULT_CATS):
        c.execute("INSERT INTO categorias (usuario_id, nome, pct, ordem) VALUES (?,?,?,?)",
                  (uid, nome, pct, i))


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
    payload = json.dumps({"from": RESEND_FROM, "to": [destino], "subject": assunto,
                          "text": corpo}).encode("utf-8")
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
def _receita(c, uid):
    return c.execute("SELECT salario, outras, investimentos FROM receitas WHERE usuario_id=?", (uid,)).fetchone()


def estado(uid):
    with conn() as c:
        r = _receita(c, uid)
        cats = []
        for row in c.execute("SELECT id, nome, pct FROM categorias WHERE usuario_id=? ORDER BY ordem, id", (uid,)):
            ds = [dict(x) for x in c.execute(
                "SELECT id, descricao, valor, criado_em FROM despesas WHERE categoria_id=? AND usuario_id=? ORDER BY id",
                (row["id"], uid))]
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
    with conn() as c:
        if c.execute("SELECT 1 FROM usuarios WHERE email=?", (email,)).fetchone():
            raise ValueError("Este e-mail já está cadastrado")
        ts = iso(agora())
        cur = c.execute("INSERT INTO usuarios (email, nome, senha_hash, criado_em, aceite_lgpd_em) VALUES (?,?,?,?,?)",
                        (email, nome, hash_senha(senha), ts, ts))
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


@rota("GET", r"/api/exportar")
def _exportar(d, uid):
    with conn() as c:
        u = c.execute("SELECT nome, email FROM usuarios WHERE id=?", (uid,)).fetchone()
        r = _receita(c, uid)
        cats = []
        for row in c.execute("SELECT id, nome, pct FROM categorias WHERE usuario_id=? ORDER BY ordem, id", (uid,)):
            ds = [dict(x) for x in c.execute(
                "SELECT descricao, valor, criado_em FROM despesas WHERE categoria_id=? AND usuario_id=? ORDER BY id",
                (row["id"], uid))]
            cats.append({"nome": row["nome"], "percentual": row["pct"], "lancamentos": ds})
    with conn() as c:
        emp_todas = [dict(x) for x in c.execute("SELECT * FROM empresas WHERE usuario_id=? ORDER BY id", (uid,))]
        pj_meses = [dict(x) for x in c.execute(
            "SELECT empresa_id, mes, meta_faturamento, faturamento_real FROM pj_meses WHERE usuario_id=? ORDER BY mes", (uid,))]
        pj_custos = [dict(x) for x in c.execute(
            "SELECT empresa_id, mes, grupo, item, valor FROM pj_custos WHERE usuario_id=? ORDER BY id", (uid,))]
    dados = {"gerado_em": iso(agora()), "conta": dict(u), "receitas": dict(r), "categorias": cats,
             "empresas": emp_todas, "pj_meses": pj_meses, "pj_custos": pj_custos,
             "pj_percentuais": _pj_pct_export(uid)}
    return 200, dados, {"Content-Disposition": 'attachment; filename="arkus-meus-dados.json"'}


# -- orçamento: todas as operações filtram pelo usuário logado --
@rota("GET", r"/api/estado")
def _get_estado(d, uid):
    return 200, estado(uid)


@rota("PUT", r"/api/receitas")
def _put_receitas(d, uid):
    with conn() as c:
        atual = _receita(c, uid)
        s = money(d["salario"], "Salário / Renda") if "salario" in d else atual["salario"]
        o = money(d["outras"], "Outras Rendas") if "outras" in d else atual["outras"]
        i = money(d["investimentos"], "Investimentos") if "investimentos" in d else atual["investimentos"]
        c.execute("UPDATE receitas SET salario=?, outras=?, investimentos=? WHERE usuario_id=?", (s, o, i, uid))
    return 200, estado(uid)


@rota("POST", r"/api/categorias")
def _post_categoria(d, uid):
    nome = txt(d.get("nome"), "Nome da categoria", 60)
    pct = money(d.get("pct", 0), "Percentual", 0, 100)
    with conn() as c:
        ordem = c.execute("SELECT COALESCE(MAX(ordem), -1) + 1 FROM categorias WHERE usuario_id=?", (uid,)).fetchone()[0]
        c.execute("INSERT INTO categorias (usuario_id, nome, pct, ordem) VALUES (?,?,?,?)", (uid, nome, pct, ordem))
    return 201, estado(uid)


def _categoria_do_usuario(c, uid, cid):
    if not c.execute("SELECT 1 FROM categorias WHERE id=? AND usuario_id=?", (cid, uid)).fetchone():
        raise LookupError("categoria não encontrada")


@rota("PUT", r"/api/categorias/(\d+)")
def _put_categoria(d, uid, cid):
    cid = inteiro(cid, "Categoria")
    with conn() as c:
        _categoria_do_usuario(c, uid, cid)
        if "nome" in d:
            c.execute("UPDATE categorias SET nome=? WHERE id=? AND usuario_id=?",
                      (txt(d["nome"], "Nome da categoria", 60), cid, uid))
        if "sugerido" in d:  # edição pelo valor em R$: o percentual é recalculado pela receita
            valor = money(d["sugerido"], "Valor sugerido")
            rec = c.execute("SELECT salario + outras AS rec FROM receitas WHERE usuario_id=?", (uid,)).fetchone()["rec"]
            if rec <= 0:
                raise ValueError("Informe a receita do mês antes de definir valores sugeridos")
            pct_calc = valor / rec * 100
            if pct_calc > 100:
                raise ValueError("O valor sugerido não pode ser maior que a receita do mês")
            c.execute("UPDATE categorias SET pct=? WHERE id=? AND usuario_id=?", (round(pct_calc, 2), cid, uid))
        if "pct" in d:
            c.execute("UPDATE categorias SET pct=? WHERE id=? AND usuario_id=?",
                      (money(d["pct"], "Percentual", 0, 100), cid, uid))
    return 200, estado(uid)


@rota("DELETE", r"/api/categorias/(\d+)")
def _del_categoria(d, uid, cid):
    cid = inteiro(cid, "Categoria")
    with conn() as c:
        if c.execute("DELETE FROM categorias WHERE id=? AND usuario_id=?", (cid, uid)).rowcount == 0:
            raise LookupError("categoria não encontrada")
    return 200, estado(uid)


@rota("POST", r"/api/despesas")
def _post_despesa(d, uid):
    cid = inteiro(d.get("categoria_id"), "Categoria")
    desc = txt(d.get("descricao"), "Descrição", 80)
    valor = money(d.get("valor"), "Valor")
    with conn() as c:
        _categoria_do_usuario(c, uid, cid)
        c.execute("INSERT INTO despesas (usuario_id, categoria_id, descricao, valor, criado_em) VALUES (?,?,?,?,?)",
                  (uid, cid, desc, valor, iso(agora())))
    return 201, estado(uid)


def _despesa_do_usuario(c, uid, did):
    if not c.execute("SELECT 1 FROM despesas WHERE id=? AND usuario_id=?", (did, uid)).fetchone():
        raise LookupError("lançamento não encontrado")


@rota("PUT", r"/api/despesas/(\d+)")
def _put_despesa(d, uid, did):
    did = inteiro(did, "Lançamento")
    with conn() as c:
        _despesa_do_usuario(c, uid, did)
        if "descricao" in d:
            c.execute("UPDATE despesas SET descricao=? WHERE id=? AND usuario_id=?",
                      (txt(d["descricao"], "Descrição", 80), did, uid))
        if "valor" in d:
            c.execute("UPDATE despesas SET valor=? WHERE id=? AND usuario_id=?",
                      (money(d["valor"], "Valor"), did, uid))
    return 200, estado(uid)


@rota("DELETE", r"/api/despesas/(\d+)")
def _del_despesa(d, uid, did):
    did = inteiro(did, "Lançamento")
    with conn() as c:
        if c.execute("DELETE FROM despesas WHERE id=? AND usuario_id=?", (did, uid)).rowcount == 0:
            raise LookupError("lançamento não encontrado")
    return 200, estado(uid)


@rota("PUT", r"/api/categorias/(\d+)/realizado")
def _put_realizado_categoria(d, uid, cid):
    """Define o realizado total da categoria. O lançamento de ajuste guarda a diferença, então a soma
    dos lançamentos continua igual ao total mostrado na tela."""
    cid = inteiro(cid, "Categoria")
    alvo = money(d.get("realizado"), "Realizado", 0, 1e10)
    with conn() as c:
        _categoria_do_usuario(c, uid, cid)
        # um único lançamento de ajuste por categoria: cada edição o atualiza, e não cria mais um
        sem_ajuste = c.execute("SELECT COALESCE(SUM(valor), 0) FROM despesas WHERE categoria_id=? AND usuario_id=? "
                               "AND descricao!=?", (cid, uid, "Ajuste do realizado")).fetchone()[0]
        novo_ajuste = round(alvo - sem_ajuste, 2)
        ajuste = c.execute("SELECT id FROM despesas WHERE categoria_id=? AND usuario_id=? AND descricao=? ORDER BY id",
                           (cid, uid, "Ajuste do realizado")).fetchall()
        if novo_ajuste == 0:
            for r in ajuste:
                c.execute("DELETE FROM despesas WHERE id=?", (r["id"],))
        elif ajuste:
            c.execute("UPDATE despesas SET valor=? WHERE id=?", (novo_ajuste, ajuste[0]["id"]))
            for r in ajuste[1:]:
                c.execute("DELETE FROM despesas WHERE id=?", (r["id"],))
        else:
            c.execute("INSERT INTO despesas (usuario_id, categoria_id, descricao, valor, criado_em) VALUES (?,?,?,?,?)",
                      (uid, cid, "Ajuste do realizado", novo_ajuste, iso(agora())))
    return 200, estado(uid)


@rota("POST", r"/api/levar-reserva")
def _levar_reserva(d, uid):
    """Leva a sobra do mês para a Reserva de Emergência. O valor é calculado aqui, no momento do pedido,
    e nunca passa da falta da reserva. Um segundo pedido, sem sobra nova, não lança nada."""
    with conn() as c:
        est = estado(uid)
        r = est["resumo"]
        if r["reserva_id"] is None:
            raise ValueError("Crie uma categoria de Reserva de Emergência para receber a sobra.")
        valor = round(min(max(r["saldo"], 0.0), r["reserva_falta"]), 2)
        if valor <= 0:
            return 200, {"lancado": False, "valor": 0.0, "estado": est,
                         "mensagem": "Não há sobra a levar para a reserva neste momento."}
        c.execute("INSERT INTO despesas (usuario_id, categoria_id, descricao, valor, criado_em) VALUES (?,?,?,?,?)",
                  (uid, r["reserva_id"], "Sobra do mês para reserva", valor, iso(agora())))
    return 201, {"lancado": True, "valor": valor, "estado": estado(uid)}


@rota("POST", r"/api/backup")
def _post_backup(d, uid):
    return 201, {"arquivo": fazer_backup()}


# -- pessoa jurídica (PJ): CNPJ, faturamento mensal e custos por grupo --
SEGMENTOS = ("Comércio", "Indústria", "Serviços", "Outros")


def cnpj_valido(v):
    """Confere os dois dígitos verificadores; aceita com ou sem pontuação."""
    d = [int(x) for x in re.sub(r"\D", "", str(v if v is not None else ""))]
    if len(d) != 14 or len(set(d)) == 1:
        raise ValueError("CNPJ inválido: confira os 14 dígitos")

    def dv(base, pesos):
        r = sum(a * b for a, b in zip(base, pesos)) % 11
        return 0 if r < 2 else 11 - r

    if dv(d[:12], [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]) != d[12] or \
       dv(d[:13], [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]) != d[13]:
        raise ValueError("CNPJ inválido: os dígitos verificadores não conferem")
    return "".join(str(x) for x in d)


def mes_valido(v):
    """Mês no formato AAAA-MM, dentro de um intervalo razoável."""
    s = str(v if v is not None else "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})", s)
    if not m or not (1 <= int(m.group(2)) <= 12) or not (2000 <= int(m.group(1)) <= 2100):
        raise ValueError("Mês inválido: use o formato AAAA-MM")
    return s


def _empresa(c, uid, eid=None):
    """Empresa da conta. Com eid, confere que pertence à conta (isolamento); sem eid, usa a primeira."""
    if eid is None:
        return c.execute("SELECT * FROM empresas WHERE usuario_id=? ORDER BY id LIMIT 1", (uid,)).fetchone()
    return c.execute("SELECT * FROM empresas WHERE id=? AND usuario_id=?", (eid, uid)).fetchone()


def _eid(d):
    """empresa_id vindo da requisição (query ou corpo), ou None."""
    v = d.get("empresa_id")
    if v in (None, ""):
        return None
    return inteiro(v, "Empresa")


# Modelo de DRE da planilha PJ (Sheet0), em % da receita meta. Valores editáveis por CNPJ.
# Itens com texto são calculados pela regra: ISS (município do CNPJ), IRPJ, ADIC (adicional), CSLL.
# Presunção do lucro presumido por segmento: (IRPJ %, CSLL %). Serviços em geral = 32% nos dois.
PRES = {"Comércio": (8, 12), "Indústria": (8, 12), "Serviços": (32, 32), "Outros": (8, 12)}
REGIMES = {
    "presumido": "Lucro presumido",
    "real": "Lucro real",
    "simples": "Simples Nacional",
}
# Simples Nacional, Anexo III (serviços): (teto da faixa em R$ de receita bruta 12 meses, alíquota nominal, parcela a deduzir)
# LC 123/2006, art. 18, tabela do Anexo III, vigente 2026. Pelo texto da lei, o ISS fica dentro do DAS.
SIMPLES_ANEXO_III = [
    (180000.00, 0.060, 0.0),
    (360000.00, 0.112, 9360.0),
    (720000.00, 0.135, 17640.0),
    (1800000.00, 0.160, 35640.0),
    (3600000.00, 0.210, 125640.0),
    (4800000.00, 0.330, 648000.0),
]
# Lucro real: PIS e COFINS não cumulativos (1,65% e 7,6%). IRPJ 15% e CSLL 9% sobre o lucro, não sobre a receita.
REAL_PIS, REAL_COFINS = 1.65, 7.6
LIMITE_ACRESCIMO = 5_000_000.0  # LC 224/2025, art. 4º, § 5º
LIMITE_TRIMESTRAL = 1_250_000.0  # IN RFB 2.306/2026, art. 15, § 2º (5 mi / 4 trimestres)
CSLL_2026_LIMITE = 3_750_000.0   # Receita, V5, pergunta 13: CSLL em 2026 começa no 2º trimestre (3/4 do limite)


def _trimestre_de(mes):
    """Trimestre do calendário (1 a 4) do mês AAAA-MM."""
    return (int(mes[5:7]) - 1) // 3 + 1


def _base_trimestre(receita_trim, pres, limite=LIMITE_TRIMESTRAL, acres=0.10):
    """Base presumida do trimestre: o excedente do limite recebe o acréscimo de 10% na presunção
    (IN RFB 2.306/2026, art. 15, §§ 2º e 3º). Exemplo oficial: 1,5 mi a 8% = 122 mil."""
    normal = min(receita_trim, limite)
    excedente = max(0.0, receita_trim - limite)
    return normal * pres + excedente * pres * (1 + acres)


def _acrescimo_efetivo(receita_ano, receitas_trim):
    """Acréscimo efetivo na presunção do ano, pelo trimestre, como fração da receita (0 a 0,10).
    Só vale se a receita do ano passa de R$ 5 mi. A verificação anual (4º trimestre) não é refeita aqui."""
    if receita_ano <= LIMITE_ACRESCIMO:
        return 0.0
    excedente_total = 0.0
    for r in receitas_trim:
        excedente_total += max(0.0, r - LIMITE_TRIMESTRAL)
    # ajuste anual: o excedente pode ser limitado à receita acima de R$ 5 mi no ano (IN 2.306, art. 15, § 5º, III)
    teto_anual = max(0.0, receita_ano - LIMITE_ACRESCIMO)
    excedente_total = min(excedente_total, teto_anual) if teto_anual else 0.0
    return excedente_total / receita_ano if receita_ano else 0.0
ISS_TETO = 5.0  # LC 116/2003, art. 8º, II: maior alíquota nacional
# Cidades com a alíquota máxima conferida na lei municipal. Outras cidades ficam no teto e são marcadas.
ISS_CIDADES = {
    ("BELO HORIZONTE", "MG"): 5.0,  # Lei 8.725/2003, art. 14: 2,5%, 3% ou 5% por subitem
    ("SAO PAULO", "SP"): 5.0,       # Lei 13.701/2003, art. 16: 2%, 2,5%, 2,9% ou 5% por item
}
PJ_MODELO = [
    ("Custos variáveis", [
        ("Compras de mercadorias/produtos", 55.0, ["Comércio"]),
        ("Custo da produção (matéria-prima, insumos)", 65.0, ["Indústria"]),
        ("Custo dos serviços prestados (terceirização)", 60.0, ["Serviços"]),
        ("Outras receitas (custos variáveis)", 40.0, ["Outros"]),
    ]),
    ("Despesas com vendas", [
        ("Inadimplência", 1.7, None), ("Publicidade e propaganda", 1.0, None),
        ("Comissões de vendas", 5.0, None), ("Fretes", 1.0, None), ("Embalagens", 1.0, None),
    ]),
    ("Pessoal", [
        ("Salário", 7.0, None), ("Pró-labore", 4.0, None),
        ("Encargos trabalhistas", 5.0, None), ("Benefícios (vale, plano de saúde)", 1.0, None),
    ]),
    ("Custos administrativos", [
        ("Aluguel", 2.5, None), ("Condomínio / IPTU", 0.3, None),
        ("Água, luz, telefone, internet", 0.5, None), ("Material de escritório", 0.2, None),
        ("Despesas financeiras", 0.2, None),
    ]),
    ("Jurídico / contábil", [("Honorários contábeis", 0.2, None), ("Assessoria jurídica", 0.2, None)]),
    ("Tecnologia", [("Softwares e licenças", 0.5, None), ("Manutenção de sistemas", 0.2, None)]),
    ("Reserva e expansão", [
        ("Reserva de capital", 0.5, None), ("Depreciações", 1.0, None),
        ("Investimentos na operação", 0.5, None), ("Imprevistos (reserva de emergência)", 0.3, None),
    ]),
    ("Impostos", [
        ("ICMS", 7.5, ["Comércio", "Indústria"]),
        ("ISS", "ISS", ["Serviços"]),
        ("IPI", 10.0, ["Indústria"]),
        ("PIS (lucro presumido: 0,65%)", 0.65, None),
        ("COFINS (lucro presumido: 3%)", 3.0, None),
        ("PIS (lucro real: 1,65%)", "PIS_REAL", None),
        ("COFINS (lucro real: 7,6%)", "COFINS_REAL", None),
        ("IRPJ (15% sobre a base tributável)", "IRPJ", None),
        ("Adicional de IRPJ (10% sobre a base acima de R$ 20 mil/mês)", "ADIC", None),
        ("CSLL (9% sobre a base tributável)", "CSLL", None),
        ("DAS do Simples Nacional (inclui ISS, PIS, COFINS, IRPJ e CSLL)", "SIMPLES", None),
    ]),
]
GRUPOS_PJ = [g for g, _ in PJ_MODELO]
_NOMES_ITENS = {n for _, itens in PJ_MODELO for n, _, _ in itens}


def _sem_acento(v):
    return "".join(ch for ch in unicodedata.normalize("NFKD", str(v or "")) if not unicodedata.combining(ch)).upper()


def _iss_padrao(e):
    """ISS sugerido pelo município do CNPJ. Sem tabela conferida, usa o teto nacional e marca como não conferido."""
    if e is None:
        return ISS_TETO, False
    chave = (_sem_acento(e["municipio"]), _sem_acento(e["uf"]))
    if chave in ISS_CIDADES:
        return ISS_CIDADES[chave], True
    return ISS_TETO, False


def _simples_efetiva(rbt12):
    """Alíquota efetiva do Simples (LC 123, art. 18, § 1º-A): (RBT12 x nominal - parcela a deduzir) / RBT12."""
    if rbt12 <= 0:
        return 0.0, None
    for teto, nominal, pd in SIMPLES_ANEXO_III:
        if rbt12 <= teto:
            return round((rbt12 * nominal - pd) / rbt12 * 100, 4), nominal
    return None, None  # acima do teto do Simples: não elegível


def _lucro_real_base(c, uid, mes, meta, real_custos, lucro_informado):
    """Lucro real do mês para IRPJ e CSLL: o informado pelo usuário, ou o da planilha (receita - custos)."""
    if lucro_informado is not None:
        return float(lucro_informado), "informado"
    return float(meta - real_custos), "planilha"


def _aplica_regime(nome, regime):
    """Cada imposto só existe no regime a que pertence. No Simples, o DAS (que inclui o ISS) substitui os demais."""
    if nome.startswith("DAS"):
        return regime == "simples"
    if regime == "simples":
        # no Simples, a própria alíquota do DAS cobre PIS, COFINS, IRPJ, CSLL e ISS
        return nome not in ("ISS",) and not nome.startswith(("PIS", "COFINS", "IRPJ", "Adicional de IRPJ", "CSLL"))
    if nome.startswith(("PIS (lucro real", "COFINS (lucro real")):  # não cumulativos
        return regime == "real"
    if nome.startswith(("PIS (lucro presumido", "COFINS (lucro presumido")):  # cumulativos
        return regime == "presumido"
    return True  # IRPJ, adicional e CSLL existem nos dois regimes; o valor depende da base


def _pct_padrao(p, seg, meta, iss, regime="presumido", simples_pct=None, acresc_pct=0.0,
                lucro_pct=0.0, lucro_base=0.0, credito_pct=0.0):
    """Percentual padrão de um item, em % da receita, conforme o regime do CNPJ.
    p: valor fixo, ou um código: ISS, IRPJ, ADIC, CSLL, SIMPLES, PIS_REAL, COFINS_REAL."""
    pi, pc = PRES.get(seg, (32, 32))
    if regime == "presumido":
        pi, pc = pi * (1 + acresc_pct), pc * (1 + acresc_pct)
    if p == "ISS":
        return round(iss, 4)
    if p == "SIMPLES":  # o DAS só existe no Simples; nos outros regimes vale zero
        return round(simples_pct or 0.0, 4) if regime == "simples" else 0.0
    if regime == "simples":
        # no Simples, o DAS substitui PIS, COFINS, IRPJ e CSLL; o ISS já está dentro dele
        return 0.0
    if p == "PIS_REAL":
        # PIS não cumulativo: 1,65% sobre a receita, menos o crédito (1,65% sobre a base de crédito)
        if regime != "real":
            return 0.0
        return round(REAL_PIS * (1 - credito_pct), 4)
    if p == "COFINS_REAL":
        if regime != "real":
            return 0.0
        return round(REAL_COFINS * (1 - credito_pct), 4)
    if p == "IRPJ":
        if regime == "presumido":
            return round(15 * pi / 100, 4)
        return 0.0 if regime != "real" else round(15 * lucro_pct, 4)
    if p == "CSLL":
        if regime == "presumido":
            return round(9 * pc / 100, 4)
        return 0.0 if regime != "real" else round(9 * lucro_pct, 4)
    if p == "ADIC":  # 10% sobre a base mensal acima de R$ 20 mil (equivale a R$ 60 mil no trimestre)
        if meta <= 0:
            return 0.0
        if regime == "presumido":
            return round(10 * max(0.0, pi / 100 * meta - 20000) / meta, 4)
        if regime == "real" and lucro_base > 20000:
            return round(10 * (lucro_base - 20000) / meta, 4)
        return 0.0
    if isinstance(p, str):  # código não tratado acima: não deve chegar aqui
        return 0.0
    return float(p)


def _mes_deslocado(mes, delta):
    t = int(mes[:4]) * 12 + (int(mes[5:7]) - 1) + delta
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def _pj_pct_export(uid):
    with conn() as c:
        return [dict(x) for x in c.execute("SELECT empresa_id, chave, pct FROM pj_pct WHERE usuario_id=?", (uid,))]


def _pj_resumo(c, uid, mes, eid=None):
    e = _empresa(c, uid, eid)
    if eid is not None and e is None:
        raise LookupError("empresa não encontrada")
    eid = e["id"] if e else None
    seg = e["segmento"] if e else "Serviços"
    m = c.execute("SELECT meta_faturamento, faturamento_real FROM pj_meses WHERE empresa_id=? AND mes=?",
                  (eid, mes)).fetchone()
    meta, real = (m["meta_faturamento"], m["faturamento_real"]) if m else (0.0, 0.0)
    meses = []
    for k in range(11, -1, -1):
        mm = _mes_deslocado(mes, -k)
        r = c.execute("SELECT meta_faturamento, faturamento_real FROM pj_meses WHERE empresa_id=? AND mes=?",
                      (eid, mm)).fetchone()
        meses.append({"mes": mm, "meta": r["meta_faturamento"] if r else 0.0,
                      "real": r["faturamento_real"] if r else 0.0})
    lanc = [dict(x) for x in c.execute(
        "SELECT id, grupo, item, valor FROM pj_custos WHERE empresa_id=? AND mes=? ORDER BY id", (eid, mes))]
    iss_def, iss_ok = _iss_padrao(e)
    regime = (e["regime"] if e and "regime" in e.keys() else "presumido") or "presumido"
    receita_ano = float(e["receita_anual_informada"]) if e and "receita_anual_informada" in e.keys() else 0.0
    # receita do ano por trimestre: usa o realizado do mês; sem realizado, a meta (o modelo não guarda o real do ano todo)
    ano = mes[:4]
    recs = {1: 0.0, 2: 0.0, 3: 0.0, 4: 0.0}
    for mm in c.execute("SELECT mes, meta_faturamento, faturamento_real FROM pj_meses WHERE empresa_id=? AND mes LIKE ?",
                        (eid, ano + "-%")):
        v = mm["faturamento_real"] or mm["meta_faturamento"] or 0.0
        recs[_trimestre_de(mm["mes"])] += v
    receitas_trim = [recs[k] for k in (1, 2, 3, 4)]
    # acréscimo de 10% na presunção só sobre a receita do ano acima de R$ 5 milhões (LC 224/2025, art. 4º, § 5º).
    # Aproximação pelo mês: a parte do mês que ultrapassa o limite recebe o acréscimo.
    acresc_pct = 0.0
    if regime == "presumido" and receita_ano > LIMITE_ACRESCIMO and meta > 0:
        acresc_pct = 0.10 * _acrescimo_efetivo(receita_ano, receitas_trim)
    # Simples usa a receita bruta dos 12 meses. Sem a receita anual informada, estima pela meta do mês x 12.
    base_rbt12 = receita_ano if receita_ano > 0 else meta * 12
    # lucro real: base de IRPJ e CSLL. Sem informado, usa meta menos custos da planilha (sem impostos, que dependem do lucro)
    lucro_inf = e["lucro_real_informado"] if e and "lucro_real_informado" in e.keys() else None
    custos_sem_imposto = sum(x["valor"] for x in lanc if x["grupo"] != "Impostos")
    lucro_base, lucro_origem = _lucro_real_base(c, uid, mes, meta, custos_sem_imposto, lucro_inf)
    lucro_pct = (lucro_base / meta) if meta > 0 else 0.0
    # crédito de PIS/COFINS como fração da receita: a base de crédito (compras) limitada à meta do mês
    base_cred = e["base_credito_pis_cofins"] if e and "base_credito_pis_cofins" in e.keys() else None
    credito_pct = (min(base_cred, meta) / meta) if (base_cred and meta > 0 and regime == "real") else 0.0
    simples_pct, nominal = _simples_efetiva(base_rbt12)
    over = {r["chave"]: r["pct"] for r in c.execute("SELECT chave, pct FROM pj_pct WHERE empresa_id=?", (eid,))}
    grupos, sug_total, real_total, pct_total = [], 0.0, 0.0, 0.0
    for g, itens in PJ_MODELO:
        aplic = []
        for n, p, segs in itens:
            if segs is not None and seg not in segs:
                continue
            if not _aplica_regime(n, regime):
                continue
            padrao = _pct_padrao(p, seg, meta, iss_def, regime, simples_pct, acresc_pct, lucro_pct, lucro_base,
                                 credito_pct)
            pct = over.get(n, padrao)
            aplic.append({"chave": n, "nome": n, "pct": round(pct, 4), "padrao": padrao, "editado": n in over,
                          "sugerido": round(meta * pct / 100, 2)})
        pct_g = round(sum(x["pct"] for x in aplic), 4)
        sug_g = round(sum(x["sugerido"] for x in aplic), 2)
        real_g = round(sum(x["valor"] for x in lanc if x["grupo"] == g), 2)
        pct_total += pct_g
        sug_total += sug_g
        real_total += real_g
        grupos.append({"nome": g, "pct": pct_g, "sugerido": sug_g, "realizado": real_g,
                       "diferenca": round(sug_g - real_g, 2), "itens": aplic,
                       "lancamentos": [x for x in lanc if x["grupo"] == g]})
    # A margem é o ajuste que fecha 100%: sobe ou desce conforme os percentuais editados.
    pct_margem = round(100 - pct_total, 4)
    valor_margem = round(meta * pct_margem / 100, 2)
    if meta == 0:
        situacao = "sem_meta"
    elif pct_margem > 0:
        situacao = "lucro"
    elif pct_margem < 0:
        situacao = "prejuizo"
    else:
        situacao = "zerado"
    real_total = round(real_total, 2)
    return {
        "mes": mes,
        "empresa": dict(e) if e else None,
        "segmentos": list(SEGMENTOS),
        "meses": meses,
        "faturamento": {
            "meta": meta, "real": real,
            "diferenca": round(real - meta, 2),
            "variacao_pct": round((real - meta) / meta * 100, 2) if meta else None,
        },
        "iss": {"pct": iss_def, "confirmado": iss_ok, "municipio": (e["municipio"] if e else "") or "",
                "uf": (e["uf"] if e else "") or ""},
        "lucro_real": {"base": round(lucro_base, 2), "origem": lucro_origem if regime == "real" else None,
                       "informado": lucro_inf,
                       "credito_pis_cofins": round(credito_pct * meta, 2) if meta else 0.0,
                       "base_credito_informada": base_cred},
        "regime": {"codigo": regime, "nome": REGIMES.get(regime, regime),
                   "receita_anual": receita_ano, "acima_limite": receita_ano > LIMITE_ACRESCIMO,
                   "acrescimo_pct": round(acresc_pct * 100, 4),
                   "simples_efetiva": simples_pct, "simples_nominal": nominal},
        "grupos": grupos,
        "margem": {"pct": pct_margem, "valor": valor_margem, "situacao": situacao},
        "resumo": {
            "despesas_sugeridas": round(sug_total, 2), "despesas_realizadas": real_total,
            "sobra_real": round(real - real_total, 2),
            "sobra_sugerida": valor_margem,
            "sem_meta": meta == 0,
            "soma_pct": round(pct_total + pct_margem, 4),
        },
    }


@rota("PUT", r"/api/pj/percentuais")
def _put_percentual(d, uid):
    chave = d.get("chave")
    if chave not in _NOMES_ITENS:
        raise ValueError("Item de percentual inválido")
    pct = money(d.get("pct"), "Percentual", 0, 100)
    with conn() as c:
        e = _empresa(c, uid, _eid(d))
        if e is None:
            raise LookupError("cadastre a empresa antes de editar percentuais")
        c.execute("INSERT INTO pj_pct (usuario_id, empresa_id, chave, pct) VALUES (?,?,?,?) "
                  "ON CONFLICT(empresa_id, chave) DO UPDATE SET pct=excluded.pct", (uid, e["id"], chave, pct))
    return 200, {"ok": True}


@rota("DELETE", r"/api/pj/percentuais/([^/]+)")
def _del_percentual(d, uid, chave):
    chave = unquote(chave)
    if chave not in _NOMES_ITENS:
        raise ValueError("Item de percentual inválido")
    with conn() as c:
        e = _empresa(c, uid, _eid(d))
        if e is None:
            raise LookupError("empresa não encontrada")
        c.execute("DELETE FROM pj_pct WHERE empresa_id=? AND chave=?", (e["id"], chave))
    return 200, {"ok": True}


@rota("GET", r"/api/pj/regimes")
def _regimes(d, uid):
    return 200, {"regimes": [{"codigo": k, "nome": v} for k, v in REGIMES.items()]}


@rota("GET", r"/api/pj")
def _get_pj(d, uid):
    mes = mes_valido(d.get("mes") or agora().strftime("%Y-%m"))
    with conn() as c:
        return 200, _pj_resumo(c, uid, mes, _eid(d))


@rota("GET", r"/api/pj/empresas")
def _lista_empresas(d, uid):
    with conn() as c:
        rows = [dict(x) for x in c.execute(
            "SELECT id, cnpj, razao_social, nome_fantasia, municipio, uf, regime, segmento FROM empresas "
            "WHERE usuario_id=? ORDER BY id", (uid,))]
    return 200, {"empresas": rows}


@rota("DELETE", r"/api/pj/empresas/(\d+)")
def _excluir_empresa(d, uid, eid):
    eid = inteiro(eid, "Empresa")
    with conn() as c:
        if c.execute("SELECT 1 FROM empresas WHERE id=? AND usuario_id=?", (eid, uid)).fetchone() is None:
            raise LookupError("empresa não encontrada")
        # apaga a empresa e tudo que é dela (meses, custos e percentuais). Custos não têm FK para empresas
        # em bancos antigos, então são apagados explicitamente. As demais empresas da conta não são tocadas.
        c.execute("DELETE FROM pj_custos WHERE empresa_id=? AND usuario_id=?", (eid, uid))
        c.execute("DELETE FROM pj_pct WHERE empresa_id=? AND usuario_id=?", (eid, uid))
        c.execute("DELETE FROM pj_meses WHERE empresa_id=? AND usuario_id=?", (eid, uid))
        c.execute("DELETE FROM empresas WHERE id=? AND usuario_id=?", (eid, uid))
    return 200, {"ok": True}


@rota("GET", r"/api/pj/cnpj/(\d{14})")
def _consulta_cnpj(d, uid, bruto):
    """Dados públicos da Receita via BrasilAPI. Só o número do CNPJ sai daqui; o usuário confere e edita."""
    cnpj = cnpj_valido(bruto)
    import urllib.request
    import urllib.error
    req = urllib.request.Request(f"https://brasilapi.com.br/api/cnpj/v1/{cnpj}",
                                 headers={"User-Agent": "arkus-financas/1.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as f:
            j = json.loads(f.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError("CNPJ não encontrado na Receita. Confira o número ou preencha manualmente.")
        raise ValueError("Consulta indisponível agora. Preencha os dados manualmente.")
    except Exception:
        raise ValueError("Consulta indisponível agora. Preencha os dados manualmente.")
    return 200, {
        "cnpj": cnpj,
        "razao_social": str(j.get("razao_social") or "")[:120],
        "nome_fantasia": str(j.get("nome_fantasia") or "")[:120],
        "uf": str(j.get("uf") or "")[:2],
        "municipio": str(j.get("municipio") or "")[:80],
        "cnae": str(j.get("cnae_fiscal") or ""),
        "cnae_descricao": str(j.get("cnae_fiscal_descricao") or "")[:160],
        "porte": str(j.get("porte") or "")[:40],
        "situacao": str(j.get("descricao_situacao_cadastral") or "")[:40],
    }


# Simulação de financiamento (não guarda nada). Sistema Price. Sem IOF, tarifas nem seguros.
TIPOS_FIN = {"veiculo": "Veículo", "imovel": "Imóvel", "pessoal": "Crédito pessoal",
             "capital_giro": "Capital de giro (PJ)"}


@rota("POST", r"/api/financiamento/simular")
def _simular(d, uid):
    valor = money(d.get("valor"), "Valor financiado", 1, 5_000_000)
    try:
        prazo = int(str(d.get("prazo_meses") or "").strip())
    except ValueError:
        raise ValueError("Prazo: informe um número inteiro de meses")
    if not 1 <= prazo <= 360:
        raise ValueError("Prazo: entre 1 e 360 meses")
    unidade = d.get("unidade")
    if unidade not in ("am", "aa"):
        raise ValueError("Unidade da taxa: escolha ao mês ou ao ano")
    taxa = money(d.get("taxa"), "Taxa de juros", 0, 500)
    tipo = d.get("tipo")
    if tipo not in TIPOS_FIN:
        raise ValueError("Tipo de financiamento inválido")
    i = taxa / 100 if unidade == "am" else (1 + taxa / 100) ** (1 / 12) - 1
    parcela = valor / prazo if i == 0 else valor * i / (1 - (1 + i) ** -prazo)
    total = parcela * prazo
    return 200, {
        "tipo": TIPOS_FIN[tipo],
        "parcela": round(parcela, 2),
        "total": round(total, 2),
        "juros": round(total - valor, 2),
        "taxa_am": round(i * 100, 4),
        "taxa_aa": round(((1 + i) ** 12 - 1) * 100, 2),
        "prazo_meses": prazo,
    }


@rota("PUT", r"/api/pj/empresa")
def _put_empresa(d, uid):
    cnpj = cnpj_valido(d.get("cnpj"))
    razao = txt(d.get("razao_social"), "Razão social", 120)
    fantasia = txt(d.get("nome_fantasia") or "-", "Nome fantasia", 120) if d.get("nome_fantasia") else ""
    uf = txt(d.get("uf") or "", "UF", 2).upper()[:2] if d.get("uf") else ""
    municipio = txt(d.get("municipio") or "-", "Município", 80) if d.get("municipio") else ""
    cnae = re.sub(r"\D", "", str(d.get("cnae") or ""))[:7]
    cnae_desc = txt(d.get("cnae_descricao") or "-", "CNAE", 160) if d.get("cnae_descricao") else ""
    porte = txt(d.get("porte") or "-", "Porte", 40) if d.get("porte") else ""
    situacao = txt(d.get("situacao") or "-", "Situação", 40) if d.get("situacao") else ""
    seg = d.get("segmento") if d.get("segmento") in SEGMENTOS else "Serviços"
    regime = d.get("regime") if d.get("regime") in REGIMES else "presumido"
    receita_ano = money(d.get("receita_anual_informada") or 0, "Receita bruta anual", 0, 1e12)
    lucro_inf = None
    if d.get("lucro_real_informado") not in (None, ""):
        lucro_inf = money(d.get("lucro_real_informado"), "Lucro real informado", -1e12, 1e12)
    base_cred = None
    if d.get("base_credito_pis_cofins") not in (None, ""):
        base_cred = money(d.get("base_credito_pis_cofins"), "Base de crédito de PIS/COFINS", 0, 1e12)
    eid = _eid(d)
    with conn() as c:
        if eid is None:
            # nova empresa da conta (o mesmo CNPJ não pode repetir na conta)
            if c.execute("SELECT 1 FROM empresas WHERE usuario_id=? AND cnpj=?", (uid, cnpj)).fetchone():
                raise ValueError("Esta empresa já está cadastrada nesta conta")
            cur = c.execute("""INSERT INTO empresas (usuario_id, cnpj, razao_social, nome_fantasia, uf, municipio, cnae,
                     cnae_descricao, porte, situacao, segmento, regime, receita_anual_informada,
                     lucro_real_informado, base_credito_pis_cofins, criado_em)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (uid, cnpj, razao, fantasia, uf, municipio, cnae, cnae_desc, porte, situacao, seg, regime,
                   receita_ano, lucro_inf, base_cred, iso(agora())))
            return 201, {"ok": True, "empresa_id": cur.lastrowid}
        if _empresa(c, uid, eid) is None:
            raise LookupError("empresa não encontrada")
        dup = c.execute("SELECT 1 FROM empresas WHERE usuario_id=? AND cnpj=? AND id!=?", (uid, cnpj, eid)).fetchone()
        if dup:
            raise ValueError("Já existe outra empresa com este CNPJ nesta conta")
        c.execute("""UPDATE empresas SET cnpj=?, razao_social=?, nome_fantasia=?, uf=?, municipio=?, cnae=?,
                     cnae_descricao=?, porte=?, situacao=?, segmento=?, regime=?, receita_anual_informada=?,
                     lucro_real_informado=?, base_credito_pis_cofins=? WHERE id=? AND usuario_id=?""",
                  (cnpj, razao, fantasia, uf, municipio, cnae, cnae_desc, porte, situacao, seg, regime,
                   receita_ano, lucro_inf, base_cred, eid, uid))
    return 200, {"ok": True, "empresa_id": eid}


@rota("PUT", r"/api/pj/mes")
def _put_pj_mes(d, uid):
    mes = mes_valido(d.get("mes"))
    meta = money(d.get("meta_faturamento", 0), "Meta de faturamento")
    real = money(d.get("faturamento_real", 0), "Faturamento real")
    with conn() as c:
        e = _empresa(c, uid, _eid(d))
        if e is None:
            raise LookupError("cadastre a empresa antes de lançar faturamento")
        c.execute("""INSERT INTO pj_meses (usuario_id, empresa_id, mes, meta_faturamento, faturamento_real)
                     VALUES (?,?,?,?,?)
                     ON CONFLICT(empresa_id, mes) DO UPDATE SET meta_faturamento=excluded.meta_faturamento,
                     faturamento_real=excluded.faturamento_real""", (uid, e["id"], mes, meta, real))
    return 200, {"ok": True}


@rota("POST", r"/api/pj/custos")
def _post_pj_custo(d, uid):
    mes = mes_valido(d.get("mes"))
    grupo = d.get("grupo")
    if grupo not in GRUPOS_PJ:
        raise ValueError("Grupo de custo inválido")
    item = txt(d.get("item"), "Item", 80)
    valor = money(d.get("valor"), "Valor")
    with conn() as c:
        e = _empresa(c, uid, _eid(d))
        if e is None:
            raise LookupError("cadastre a empresa antes de lançar custos")
        c.execute("INSERT INTO pj_custos (usuario_id, empresa_id, mes, grupo, item, valor) VALUES (?,?,?,?,?,?)",
                  (uid, e["id"], mes, grupo, item, valor))
    return 201, {"ok": True}


@rota("PUT", r"/api/pj/grupo-realizado")
def _put_grupo_realizado(d, uid):
    """Define o realizado total de um grupo da DRE (um só lançamento de ajuste por grupo e mês).
    Como no PF: o total mostrado é sempre a soma dos lançamentos."""
    mes = mes_valido(d.get("mes"))
    grupo = d.get("grupo")
    if grupo not in GRUPOS_PJ:
        raise ValueError("Grupo de custo inválido")
    alvo = money(d.get("realizado"), "Realizado", 0, 1e12)
    with conn() as c:
        e = _empresa(c, uid, _eid(d))
        if e is None:
            raise LookupError("cadastre a empresa antes de lançar custos")
        sem_ajuste = c.execute("SELECT COALESCE(SUM(valor), 0) FROM pj_custos WHERE empresa_id=? AND mes=? AND grupo=? "
                               "AND item!=?", (e["id"], mes, grupo, "Ajuste do realizado")).fetchone()[0]
        novo = round(alvo - sem_ajuste, 2)
        ajuste = c.execute("SELECT id FROM pj_custos WHERE empresa_id=? AND mes=? AND grupo=? AND item=? ORDER BY id",
                           (e["id"], mes, grupo, "Ajuste do realizado")).fetchall()
        if novo == 0:
            for r in ajuste:
                c.execute("DELETE FROM pj_custos WHERE id=?", (r["id"],))
        elif ajuste:
            c.execute("UPDATE pj_custos SET valor=? WHERE id=?", (novo, ajuste[0]["id"]))
            for r in ajuste[1:]:
                c.execute("DELETE FROM pj_custos WHERE id=?", (r["id"],))
        else:
            c.execute("INSERT INTO pj_custos (usuario_id, empresa_id, mes, grupo, item, valor) VALUES (?,?,?,?,?,?)",
                      (uid, e["id"], mes, grupo, "Ajuste do realizado", novo))
    return 200, {"ok": True}


@rota("DELETE", r"/api/pj/custos/(\d+)")
def _del_pj_custo(d, uid, cid):
    cid = inteiro(cid, "Custo")
    with conn() as c:
        if c.execute("DELETE FROM pj_custos WHERE id=? AND usuario_id=?", (cid, uid)).rowcount == 0:
            raise LookupError("lançamento não encontrado")
    return 200, {"ok": True}


PAGE = r"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ARKUS-Finanças</title>
<style>
:root{--bg:#07090d;--card:#12161e;--line:#222a38;--txt:#e8ecf3;--mut:#8a94a6;--ouro:#d4af37;--verde:#2e7d32;--verm:#c62828;--az:#1565c0}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,Segoe UI,Arial,sans-serif;color:var(--txt);min-height:100vh;
background:radial-gradient(1200px 600px at 10% -10%,#1b2433,transparent),var(--bg)}
.hide{display:none!important}
/* entrada */
#entrada{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px}
.caixa{width:100%;max-width:420px;background:var(--card);border:1px solid var(--line);border-radius:20px;padding:28px;box-shadow:0 20px 60px rgba(0,0,0,.45)}
.caixa img{display:block;width:150px;height:150px;margin:0 auto 6px;border-radius:14px}
.lema{text-align:center;color:var(--mut);font-size:13px;margin:0 0 18px}
h1{font-size:20px;margin:0 0 4px;text-align:center;letter-spacing:.5px}
h1 span{color:var(--ouro)}
label{display:block;font-size:12px;color:var(--mut);margin:12px 0 4px}
input{width:100%;background:#0c1017;border:1px solid var(--line);color:var(--txt);border-radius:10px;padding:10px 12px;font-size:14px}
input:focus{outline:none;border-color:var(--ouro)}
select{width:100%;background:#0c1017;border:1px solid var(--line);color:var(--txt);border-radius:10px;padding:10px 12px;font-size:14px}
.senha{position:relative}.senha input{padding-right:44px}
.olho{position:absolute;right:6px;top:50%;transform:translateY(-50%);background:transparent;padding:6px 8px;color:var(--mut);font-size:16px}
button{background:var(--az);color:#fff;border:0;border-radius:10px;padding:10px 14px;cursor:pointer;font-weight:600;font-size:14px}
button:disabled{opacity:.5;cursor:default}
button.sec{background:#1d2431}button.perigo{background:var(--verm)}
.bloco{width:100%;margin-top:16px}
.link{background:none;color:var(--ouro);padding:6px 0;font-weight:600;font-size:13px;margin-top:10px;width:100%}
.aba{display:flex;gap:6px;margin-bottom:6px}.aba button{flex:1;background:#1d2431;color:var(--mut)}
.aba button.on{background:var(--ouro);color:#111}
.msg{margin-top:12px;padding:10px 12px;border-radius:10px;font-size:13px;line-height:1.5}
.msg.erro{background:rgba(198,40,40,.18);border:1px solid var(--verm)}
.msg.ok{background:rgba(46,125,50,.18);border:1px solid var(--verde)}
.termos{display:flex;gap:8px;align-items:flex-start;font-size:12px;color:var(--mut);margin-top:12px;line-height:1.5}
.termos input{width:auto;margin-top:3px}
details{margin-top:10px;font-size:12px;color:var(--mut)}
details p{line-height:1.6}
.forca{font-size:12px;margin-top:6px;color:var(--mut)}
/* app */
header{display:flex;align-items:center;justify-content:space-between;padding:18px 32px;border-bottom:1px solid var(--line);flex-wrap:wrap;gap:10px}
header .marca{display:flex;align-items:center;gap:12px}
header img{width:44px;height:44px;border-radius:10px}
h2{font-size:14px;margin:0 0 12px;color:var(--ouro);text-transform:uppercase;letter-spacing:1px}
main{display:grid;grid-template-columns:340px 1fr;gap:20px;padding:24px 32px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:18px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{color:var(--mut);font-weight:600;text-align:left;padding:8px;border-bottom:1px solid var(--line)}
td{padding:6px 8px;border-bottom:1px solid #1a2130;vertical-align:middle}
.n{text-align:right}
tr.cat td{font-weight:700;background:#171d28}
tr.sub td:first-child{padding-left:26px}
.pos{color:#66bb6a}.neg{color:#ef5350}
.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:16px}
.kpi{background:#0c1017;border:1px solid var(--line);border-radius:14px;padding:14px}
.kpi small{color:var(--mut)}.kpi b{display:block;font-size:19px;margin-top:4px}
.alerta{margin-top:12px;padding:14px;border-radius:12px;font-size:14px;line-height:1.6}
.ok{background:rgba(46,125,50,.18);border:1px solid var(--verde)}
.ruim{background:rgba(198,40,40,.18);border:1px solid var(--verm)}
.aviso{background:rgba(245,127,23,.15);border:1px solid #f57f17}
#toast{position:fixed;bottom:22px;right:22px;background:#1d2431;border:1px solid var(--ouro);padding:12px 16px;border-radius:12px;display:none;max-width:420px;z-index:9}
input.rot{background:#0c1017;border:1px solid var(--line)}
@media(max-width:900px){main{grid-template-columns:1fr;padding:16px}.kpis{grid-template-columns:1fr}}
</style></head><body>

<!-- ENTRADA: entrar, criar conta, esqueci a senha -->
<div id="entrada">
 <div class="caixa">
  <img src="/logo.png" alt="ARKUS">
  <h1>ARKUS<span>·</span>Finanças</h1>
  <p class="lema">Seu orçamento, com clareza e segurança.</p>

  <div class="aba"><button id="ab_entrar" class="on" onclick="modo('entrar')">Entrar</button><button id="ab_criar" onclick="modo('criar')">Criar conta</button></div>

  <div id="f_entrar">
   <label>E-mail</label><input id="l_email" type="email" autocomplete="username">
   <label>Senha</label>
   <div class="senha"><input id="l_senha" type="password" autocomplete="current-password"><button class="olho" type="button" onclick="olho('l_senha',this)" title="Mostrar senha">👁</button></div>
   <button class="bloco" onclick="entrar()">Entrar</button>
   <button class="link" onclick="modo('esqueci')">Esqueci a senha</button>
  </div>

  <div id="f_criar" class="hide">
   <label>Nome</label><input id="c_nome" maxlength="80" autocomplete="given-name">
   <label>E-mail</label><input id="c_email" type="email" autocomplete="email">
   <label>Senha (mín. 8, com letra, número e símbolo)</label>
   <div class="senha"><input id="c_senha" type="password" autocomplete="new-password" oninput="forca()"><button class="olho" type="button" onclick="olho('c_senha',this)" title="Mostrar senha">👁</button></div>
   <div id="forca" class="forca"></div>
   <label>Confirme a senha</label>
   <div class="senha"><input id="c_confirma" type="password" autocomplete="new-password"><button class="olho" type="button" onclick="olho('c_confirma',this)" title="Mostrar senha">👁</button></div>
   <div class="termos"><input type="checkbox" id="c_aceite"><span>Li e aceito os Termos de Uso e a Política de Privacidade (LGPD). Seus dados são usados só para o seu orçamento.</span></div>
   <details><summary>Ler os termos completos</summary>
    <p><b>Termos de uso.</b> O ARKUS-Finanças ajuda você a planejar receitas e despesas. As informações são de sua responsabilidade. Não somos instituição financeira e não garantimos rentabilidade de investimentos ou taxas de crédito.</p>
    <p><b>LGPD (Lei 13.709/2018).</b> Guardamos seu nome, e-mail e os lançamentos do orçamento para prestar o serviço. Sua senha é guardada apenas em forma protegida (hash). Você pode exportar seus dados e excluir sua conta a qualquer momento, pela tela "Minha conta".</p>
    <p><b>Confidencialidade e propriedade.</b> Os dados financeiros que você insere são sigilosos. O software, a marca e o layout pertencem à TP Capital Wealth SA. É proibido copiar, plagiar, fazer engenharia reversa ou usar o sistema para extrair dados de outros usuários.</p>
   </details>
   <button class="bloco" onclick="criarConta()">Cadastrar</button>
  </div>

  <div id="f_esqueci" class="hide">
   <p class="lema" style="margin-top:0">Informe seu e-mail. Se ele estiver cadastrado, enviaremos um link para criar uma nova senha.</p>
   <label>E-mail</label><input id="e_email" type="email">
   <button class="bloco" onclick="esqueci()">Enviar link</button>
   <button class="link" onclick="modo('entrar')">Voltar para entrar</button>
  </div>

  <div id="f_redefinir" class="hide">
   <p class="lema" style="margin-top:0">Crie uma nova senha.</p>
   <label>Nova senha (mín. 8, com letra, número e símbolo)</label>
   <div class="senha"><input id="r_senha" type="password" autocomplete="new-password"><button class="olho" type="button" onclick="olho('r_senha',this)">👁</button></div>
   <label>Confirme a nova senha</label>
   <div class="senha"><input id="r_confirma" type="password" autocomplete="new-password"><button class="olho" type="button" onclick="olho('r_confirma',this)">👁</button></div>
   <button class="bloco" onclick="redefinir()">Salvar nova senha</button>
  </div>

  <div id="msg_entrada"></div>
 </div>
</div>

<!-- APLICATIVO -->
<div id="app" class="hide">
<header>
 <div class="marca"><img src="/logo.png" alt=""><div><b style="font-size:18px">ARKUS<span style="color:var(--ouro)">·</span>Finanças</b><div id="ola" style="color:var(--mut);font-size:13px"></div></div></div>
 <div style="display:flex;gap:8px;flex-wrap:wrap">
  <button class="sec" onclick="abrirPJ()">Empresa (PJ)</button>
  <button class="sec" onclick="fazerBackup()">Fazer backup</button>
  <button class="sec" onclick="abrirConta()">Minha conta</button>
  <button class="sec" onclick="sair()">Sair</button>
 </div>
</header>
<main>
<section>
 <div class="card"><h2>Receitas do mês</h2>
  <label>Salário / Renda (R$)</label><input id="salario" inputmode="decimal" onchange="salvarReceitas()">
  <label>Outras Rendas (R$)</label><input id="outras" inputmode="decimal" onchange="salvarReceitas()">
  <label>Investimentos (R$) · não entra na distribuição</label><input id="investimentos" inputmode="decimal" onchange="salvarReceitas()">
  <p style="color:var(--mut);font-size:12px">Use vírgula para centavos, ex.: 8.000,00</p>
 </div>
 <div class="card" style="margin-top:20px"><h2>Nova categoria</h2>
  <label>Nome</label><input id="cat_nome" maxlength="60">
  <label>Percentual sugerido (%)</label><input id="cat_pct" inputmode="decimal">
  <p></p><button onclick="novaCategoria()">Adicionar categoria</button>
 </div>
</section>
<section>
 <div class="card"><h2>Resumo</h2>
  <div class="kpis" id="kpis"></div>
  <div id="alertas"></div>
 </div>
 <div class="card" style="margin-top:20px"><h2>Despesa sugerida × realizada</h2>
  <table><thead><tr><th>Categoria / lançamento</th><th class="n">Meta %</th><th class="n">Sugerido</th><th class="n">Realizado</th><th class="n">Diferença</th><th></th></tr></thead>
  <tbody id="tbody"></tbody></table>
 </div>
 <div class="card" style="margin-top:20px"><h2>Para onde foi o dinheiro</h2><div id="pizza"></div></div>
</section>
</main>
</div>

<!-- APLICATIVO PJ -->
<div id="appPJ" class="hide">
<header>
 <div class="marca"><img src="/logo.png" alt=""><div><b style="font-size:18px">ARKUS<span style="color:var(--ouro)">·</span>Finanças</b><div style="color:var(--mut);font-size:13px">Pessoa jurídica · <span id="pj_nome_emp"></span></div></div></div>
 <div style="display:flex;gap:8px;flex-wrap:wrap">
  <button class="sec" onclick="voltarPF()">← Pessoa física</button>
  <button class="sec" onclick="abrirConta()">Minha conta</button>
  <button class="sec" onclick="sair()">Sair</button>
 </div>
</header>
<main>
<section>
 <div class="card"><h2>Empresa</h2>
  <div id="pj_sem_empresa" class="alerta aviso hide"><b>Cadastre a empresa primeiro.</b><br>Sem CNPJ cadastrado, o faturamento e os custos não são gravados. Digite o CNPJ, consulte a Receita e clique em Salvar empresa.</div>
  <label>CNPJ</label>
  <div style="display:flex;gap:8px"><input id="pj_cnpj" inputmode="numeric" placeholder="00.000.000/0000-00" style="flex:1"><button class="sec" onclick="consultarCNPJ()">Consultar Receita</button></div>
  <label>Razão social</label><input id="pj_razao" maxlength="120">
  <label>Nome fantasia</label><input id="pj_fantasia" maxlength="120">
  <div style="display:grid;grid-template-columns:90px 1fr;gap:8px">
   <div><label>UF</label><input id="pj_uf" maxlength="2"></div>
   <div><label>Município</label><input id="pj_mun" maxlength="80"></div>
  </div>
  <label>CNAE (código)</label><input id="pj_cnae" maxlength="7" inputmode="numeric">
  <label>Descrição do CNAE</label><input id="pj_cnae_desc" maxlength="160">
  <label>Porte</label><input id="pj_porte" maxlength="40">
  <label>Situação cadastral</label><input id="pj_situacao" maxlength="40">
  <label>Segmento (define quais custos entram na DRE sugerida)</label>
  <select id="pj_seg"><option>Comércio</option><option>Indústria</option><option selected>Serviços</option><option>Outros</option></select>
  <p></p><button onclick="salvarEmpresa()">Salvar empresa</button>
 </div>
 <div class="card" style="margin-top:20px"><h2>Mês e faturamento</h2>
  <label>Mês</label><input id="pj_mes" type="month" onchange="abrirPJ(this.value)">
  <label>Meta de faturamento do mês (R$)</label><input id="pj_meta" inputmode="decimal">
  <label>Faturamento real do mês (R$)</label><input id="pj_real" inputmode="decimal">
  <p></p><button onclick="salvarMes()">Salvar faturamento</button>
 </div>
 <div class="card" style="margin-top:20px"><h2>Lançar custo</h2>
  <label>Grupo</label><select id="pj_grupo"><option value="">Escolha o grupo</option></select>
  <label>Descrição</label><input id="pj_item" maxlength="80">
  <label>Valor (R$)</label><input id="pj_valor" inputmode="decimal" placeholder="0,00">
  <p></p><button onclick="lancarCusto()">Lançar</button>
 </div>
 <div class="card" style="margin-top:20px"><h2>Simular financiamento</h2>
  <label>Tipo</label><select id="fin_tipo"><option value="veiculo">Veículo</option><option value="imovel">Imóvel</option><option value="pessoal">Crédito pessoal</option><option value="capital_giro">Capital de giro (PJ)</option></select>
  <label>Valor financiado (R$)</label><input id="fin_valor" inputmode="decimal">
  <label>Prazo (meses)</label><input id="fin_prazo" inputmode="numeric">
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
   <div><label>Taxa</label><input id="fin_taxa" inputmode="decimal" placeholder="ex.: 2,5"></div>
   <div><label>Unidade</label><select id="fin_unid"><option value="am">% ao mês</option><option value="aa">% ao ano</option></select></div>
  </div>
  <p class="lema" style="text-align:left;font-size:12px;margin:10px 0">Use a taxa que a instituição informou a você. A média do Banco Central é só referência e não garante o preço de nenhuma operação. <a href="https://www.bcb.gov.br/estatisticas/txjuros" target="_blank" rel="noopener" style="color:var(--ouro)">Ver as taxas no site do Banco Central</a>.</p>
  <button onclick="simular()">Simular</button>
  <div id="fin_res"></div>
 </div>
</section>
<section>
 <div class="card"><h2>Resumo do mês</h2>
  <div class="kpis" id="pj_kpis"></div>
  <div id="pj_alertas"></div>
 </div>
 <div class="card" style="margin-top:20px"><h2>DRE sugerida × realizada</h2>
  <table><thead><tr><th>Grupo / item</th><th class="n">%</th><th class="n">Sugerido</th><th class="n">Realizado</th><th class="n">Diferença</th><th></th></tr></thead>
  <tbody id="pj_dre"></tbody></table>
 </div>
 <div class="card" style="margin-top:20px"><h2>Últimos 12 meses</h2>
  <table><thead><tr><th>Mês</th><th class="n">Meta</th><th class="n">Real</th><th class="n">Diferença</th></tr></thead>
  <tbody id="pj_meses"></tbody></table>
 </div>
</section>
</main>
</div>

<!-- MINHA CONTA -->
<div id="conta" class="hide" style="max-width:520px;margin:30px auto;padding:0 16px">
 <div class="card">
  <h2>Minha conta</h2>
  <p id="c_dados" style="color:var(--mut);font-size:13px"></p>
  <h2 style="margin-top:20px">Trocar senha</h2>
  <label>Senha atual</label><div class="senha"><input id="s_atual" type="password" autocomplete="current-password"><button class="olho" type="button" onclick="olho('s_atual',this)">👁</button></div>
  <label>Nova senha</label><div class="senha"><input id="s_nova" type="password" autocomplete="new-password"><button class="olho" type="button" onclick="olho('s_nova',this)">👁</button></div>
  <label>Confirme a nova senha</label><div class="senha"><input id="s_conf" type="password" autocomplete="new-password"><button class="olho" type="button" onclick="olho('s_conf',this)">👁</button></div>
  <p></p><button onclick="trocarSenha()">Salvar nova senha</button>
  <h2 style="margin-top:24px">Meus dados (LGPD)</h2>
  <p style="color:var(--mut);font-size:13px">Baixe uma cópia de tudo que guardamos sobre você.</p>
  <button class="sec" onclick="exportar()">Exportar meus dados</button>
  <h2 style="margin-top:24px;color:#ef5350">Excluir conta</h2>
  <p style="color:var(--mut);font-size:13px">Apaga sua conta, seu orçamento e todos os lançamentos. Não há como desfazer.</p>
  <label>Confirme sua senha para excluir</label><div class="senha"><input id="x_senha" type="password" autocomplete="current-password"><button class="olho" type="button" onclick="olho('x_senha',this)">👁</button></div>
  <p></p><button class="perigo" onclick="excluirConta()">Excluir minha conta</button>
  <p></p><button class="link" onclick="voltarApp()">← Voltar ao orçamento</button>
 </div>
</div>

<!-- ESCOLHA: pessoa física ou empresa, logo depois de entrar -->
<div id="escolha" class="hide" style="min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px">
 <div class="caixa" style="max-width:560px">
  <img src="/logo.png" alt="ARKUS">
  <h1>Como você quer usar?</h1>
  <p class="lema">Escolha o tipo de orçamento. Você pode trocar depois.</p>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:14px">
   <button onclick="irPF()" style="padding:22px 12px;font-size:16px">Pessoa Física<br><small style="font-weight:400;opacity:.85">orçamento da família</small></button>
   <button onclick="abrirPJ()" class="sec" style="padding:22px 12px;font-size:16px">Empresa (PJ)<br><small style="font-weight:400;opacity:.85">CNPJ, DRE e faturamento</small></button>
  </div>
  <button class="link" onclick="sair()">Sair</button>
 </div>
</div>

<div id="toast"></div>
<script>
let E=null,USUARIO=null;
const fmt=v=>Number(v||0).toLocaleString('pt-BR',{style:'currency',currency:'BRL'});
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const v=id=>document.getElementById(id).value;
const dec=n=>Number(n).toLocaleString('pt-BR',{minimumFractionDigits:2,maximumFractionDigits:2});
const $=id=>document.getElementById(id);
function toast(m,err){const t=$('toast');t.textContent=m;t.style.borderColor=err?'#c62828':'#d4af37';
 t.style.display='block';clearTimeout(window._tt);window._tt=setTimeout(()=>t.style.display='none',4500);}
function olho(id,btn){const i=$(id);const mostra=i.type==='password';i.type=mostra?'text':'password';btn.textContent=mostra?'🙈':'👁';btn.title=mostra?'Ocultar senha':'Mostrar senha';}
function mostrar(id){['entrada','escolha','app','appPJ','conta'].forEach(x=>$(x).classList.toggle('hide',x!==id));}
function irPF(){iniciarPF();}
function modo(m){
 $('msg_entrada').innerHTML='';
 $('f_entrar').classList.toggle('hide',m!=='entrar');
 $('f_criar').classList.toggle('hide',m!=='criar');
 $('f_esqueci').classList.toggle('hide',m!=='esqueci');
 $('ab_entrar').classList.toggle('on',m==='entrar');$('ab_criar').classList.toggle('on',m==='criar');
}
function msg(t,ok){$('msg_entrada').innerHTML=`<div class="msg ${ok?'ok':'erro'}">${esc(t)}</div>`;}
function forca(){
 const s=v('c_senha');let p=0;
 if(s.length>=8)p++;if(/[^\W\d_]/.test(s))p++;if(/\d/.test(s))p++;if(/[^\w\s]|_/.test(s))p++;
 const t=['Muito fraca','Fraca','Boa','Forte','Muito forte'][p];const cor=['#c62828','#c62828','#f57f17','#2e7d32','#2e7d32'][p];
 $('forca').innerHTML=`Força: <b style="color:${cor}">${t}</b>. Precisa de letra, número e símbolo.`;}
async function api(metodo,url,corpo){
 const r=await fetch(url,{method:metodo,headers:{'Content-Type':'application/json'},body:corpo?JSON.stringify(corpo):undefined,credentials:'same-origin'});
 const j=await r.json().catch(()=>({erro:'resposta inválida do servidor'}));
 if(r.status===401&&url!=='/api/login'){ if(!USUARIO){return {erro:j.erro||'não autorizado',__401:true};} mostrar('entrada');modo('entrar');USUARIO=null;toast('Sessão expirada. Entre novamente.',true);return null;}
 if(!r.ok){return {erro:j.erro||'não foi possível concluir',__status:r.status};}
 return j;}
function erroDe(j){ if(!j)return true; if(j.erro){toast(j.erro,true);return true;} return false; }

// ---- entrada ----
async function entrar(){
 const j=await api('POST','/api/login',{email:v('l_email'),senha:v('l_senha')});
 if(!j)return; if(j.erro){msg(j.erro,false);return;}
 $('l_senha').value='';
 iniciarApp(j.nome);}
async function criarConta(){
 if(!$('c_aceite').checked){msg('Para criar a conta, marque que leu e aceita os termos.',false);return;}
 const j=await api('POST','/api/cadastro',{nome:v('c_nome'),email:v('c_email'),senha:v('c_senha'),confirma:v('c_confirma'),aceite:true});
 if(!j)return; if(j.erro){msg(j.erro,false);return;}
 msg('Conta criada com sucesso. Agora é só entrar.',true);
 $('l_email').value=v('c_email');
 ['c_nome','c_email','c_senha','c_confirma'].forEach(i=>$(i).value='');$('c_aceite').checked=false;$('forca').innerHTML='';
 setTimeout(()=>modo('entrar'),900);}
async function esqueci(){
 const j=await api('POST','/api/esqueci',{email:v('e_email')});
 if(!j)return; if(j.erro){msg(j.erro,false);return;}
 msg(j.mensagem,true);}
async function redefinir(){
 const tok=new URLSearchParams(location.search).get('redefinir')||'';
 const j=await api('POST','/api/redefinir',{token:tok,senha:v('r_senha'),confirma:v('r_confirma')});
 if(!j)return; if(j.erro){msg(j.erro,false);return;}
 history.replaceState(null,'','/');
 msg('Senha redefinida. Entre com a nova senha.',true);modo('entrar');$('f_redefinir').classList.add('hide');$('f_entrar').classList.remove('hide');}

async function iniciarApp(nome){
 USUARIO=nome;
 mostrar('escolha');}
async function iniciarPF(){
 $('ola').textContent='Olá, '+USUARIO+' · seu orçamento do mês';
 mostrar('app');
 const j=await api('GET','/api/estado');
 if(j&&j.categorias)render(j);}
async function sair(){
 await api('POST','/api/sair',{});
 limparTela();
 mostrar('entrada');modo('entrar');msg('Você saiu da sua conta.',true);}
function limparTela(){
 USUARIO=null;E=null;
 $('tbody').innerHTML='';$('kpis').innerHTML='';$('alertas').innerHTML='';$('pizza').innerHTML='';
 ['salario','outras','investimentos','cat_nome','cat_pct'].forEach(i=>{$(i).value='';});
 $('ola').textContent='';}
function abrirConta(){
 mostrar('conta');
 api('GET','/api/eu').then(j=>{if(j&&j.email)$('c_dados').textContent='Conta: '+j.nome+' · '+j.email;});}
function voltarApp(){mostrar('app');}
async function trocarSenha(){
 const j=await api('POST','/api/senha',{atual:v('s_atual'),nova:v('s_nova'),confirma:v('s_conf')});
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 ['s_atual','s_nova','s_conf'].forEach(i=>$(i).value='');toast('Senha alterada com sucesso.');}
async function exportar(){
 const r=await fetch('/api/exportar',{credentials:'same-origin'});
 if(!r.ok){toast('Não foi possível exportar.',true);return;}
 const blob=new Blob([await r.blob()],{type:'application/json'});
 const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='arkus-meus-dados.json';a.click();}
async function excluirConta(){
 if(!confirm('Excluir sua conta e todos os seus dados? Esta ação não tem volta.'))return;
 const j=await api('POST','/api/conta/excluir',{senha:v('x_senha')});
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 limparTela();mostrar('entrada');modo('entrar');msg('Sua conta foi excluída.',true);}

// ---- orçamento ----
function render(s){
 E=s;
 for(const id of ['salario','outras','investimentos']){
  if(document.activeElement.id!==id)$(id).value=dec(s.receitas[id]);}
 const r=s.resumo;
 $('kpis').innerHTML=`
  <div class="kpi"><small>Receita distribuída</small><b>${fmt(r.receita)}</b></div>
  <div class="kpi"><small>Despesas realizadas</small><b>${fmt(r.real_total)}</b></div>
  <div class="kpi"><small>${r.saldo>=0?'Sobra':'Déficit'}</small><b class="${r.saldo>=0?'pos':'neg'}">${fmt(r.saldo)}</b></div>`;
 let h='';
 if(r.status==='deficit'){
  h+=`<div class="alerta ruim"><b>Atenção: suas despesas superam a receita em ${fmt(-r.saldo)}.</b><br>Reduza as categorias acima da meta. Também pode buscar um empréstimo, resgatar investimentos ou usar uma entrada extra. O orçamento precisa fechar em zero.</div>`;
 }else if(r.status==='sobra'){
  h+=`<div class="alerta ok"><b>Parabéns: você teve sobra de ${fmt(r.saldo)} no mês.</b>`;
  if(r.aplicar_reserva>0)h+=`<br>${fmt(r.aplicar_reserva)} podem completar a Reserva de Emergência.<div style="margin-top:8px"><button onclick="aplicarReserva()">Levar para a Reserva de Emergência</button></div>`;
  if(r.sobra_investir>0)h+=`<br>${fmt(r.sobra_investir)} podem ir para investimentos de curto ou longo prazo.`;
  h+='</div>';
 }else{
  if(r.pct_total===100) h+=`<div class="alerta ok"><b>Orçamento zerado: receitas e despesas batem.</b></div>`;
  else h+=`<div class="alerta aviso"><b>Sobra zero, mas o planejamento não fecha.</b><br>Os percentuais somam ${dec(r.pct_total)}%, então ${fmt(r.nao_distribuido)} da receita não foi distribuído a nenhuma categoria. Ajuste as metas para somar 100%.</div>`;
 }
 if(r.pct_total!==100&&r.status!=='zerado')h+=`<div class="alerta aviso">A soma dos percentuais é ${dec(r.pct_total)}%. Ajuste para 100% para o planejamento fechar.</div>`;
 $('alertas').innerHTML=h;
 let rows='';
 for(const c of s.categorias){
  rows+=`<tr class="cat">
   <td><input value="${esc(c.nome)}" onchange="editCat(${c.id},'nome',this.value)"></td>
   <td class="n"><input style="width:80px;text-align:right" value="${dec(c.pct)}" onchange="editCat(${c.id},'pct',this.value)"></td>
   <td class="n"><input style="width:120px;text-align:right" value="${dec(c.sugerido)}" onchange="editCat(${c.id},'sugerido',this.value)"></td>
   <td class="n"><input style="width:120px;text-align:right" value="${dec(c.real)}" onchange="editRealCat(${c.id},this.value)" title="Digite o quanto gastou nesta categoria"></td>
   <td class="n ${c.diferenca>=0?'pos':'neg'}">${fmt(c.diferenca)}</td>
   <td><button class="perigo" title="Excluir categoria" onclick="delCat(${c.id})">✕</button></td></tr>`;
  for(const d of c.despesas){
   rows+=`<tr class="sub">
    <td><input value="${esc(d.descricao)}" onchange="editDesp(${d.id},'descricao',this.value)"></td>
    <td></td><td></td>
    <td class="n"><input style="width:120px;text-align:right" value="${dec(d.valor)}" onchange="editDesp(${d.id},'valor',this.value)"></td>
    <td></td><td><button class="sec" title="Excluir lançamento" onclick="delDesp(${d.id})">✕</button></td></tr>`;}
  rows+=`<tr class="sub">
   <td><input id="nd_${c.id}_d" placeholder="Novo lançamento" maxlength="80"></td><td></td><td></td>
   <td class="n"><input id="nd_${c.id}_v" placeholder="0,00" inputmode="decimal" style="width:120px;text-align:right"></td>
   <td></td><td><button onclick="addDesp(${c.id})">+</button></td></tr>`;
 }
 $('tbody').innerHTML=rows;
 $('pizza').innerHTML=pizza(s.categorias);}

function pizza(cats){
 const itens=cats.filter(c=>c.real>0).map(c=>({n:c.nome,v:c.real}));
 const total=itens.reduce((a,b)=>a+b.v,0);
 if(!total)return '<p style="color:var(--mut)">Lance despesas para ver a distribuição do realizado.</p>';
 const C=2*Math.PI*60,cores=['#d4af37','#1565c0','#2e7d32','#c62828','#8e44ad','#e67e22','#1abc9c','#7f8c8d','#f1c40f','#16a085','#d35400'];
 let acc=0,circ='',leg='';
 itens.forEach((it,i)=>{const f=it.v/total,len=f*C,cor=cores[i%cores.length];
  circ+=`<circle r="60" cx="90" cy="90" fill="none" stroke="${cor}" stroke-width="28" stroke-dasharray="${len} ${C-len}" stroke-dashoffset="${-acc}" transform="rotate(-90 90 90)"><title>${esc(it.n)}: ${fmt(it.v)} (${(f*100).toFixed(1)}%)</title></circle>`;
  acc+=len;
  leg+=`<div style="display:flex;gap:8px;align-items:center;font-size:13px;margin:5px 0"><span style="width:12px;height:12px;border-radius:3px;background:${cor}"></span>${esc(it.n)} · ${fmt(it.v)} · ${(f*100).toFixed(1)}%</div>`;});
 return `<div style="display:flex;gap:24px;align-items:center;flex-wrap:wrap"><svg width="180" height="180" viewBox="0 0 180 180">${circ}<text x="90" y="86" text-anchor="middle" fill="#8a94a6" font-size="12">Total realizado</text><text x="90" y="106" text-anchor="middle" fill="#d4af37" font-size="13" font-weight="700">${fmt(total)}</text></svg><div>${leg}</div></div>`;}

function salvarReceitas(){return aplicar(api('PUT','/api/receitas',{salario:v('salario'),outras:v('outras'),investimentos:v('investimentos')}));}
async function aplicar(p){const j=await p; if(j&&j.erro){toast(j.erro,true);return j;} if(j&&j.categorias)render(j); return j;}
function novaCategoria(){
 aplicar(api('POST','/api/categorias',{nome:v('cat_nome'),pct:v('cat_pct')})).then(j=>{if(j&&j.categorias){$('cat_nome').value='';$('cat_pct').value='';}});}
function editCat(id,campo,val){aplicar(api('PUT','/api/categorias/'+id,{[campo]:val}));}
function editRealCat(id,val){aplicar(api('PUT','/api/categorias/'+id+'/realizado',{realizado:val}));}
function delCat(id){if(confirm('Excluir esta categoria e todos os seus lançamentos?'))aplicar(api('DELETE','/api/categorias/'+id));}
function addDesp(cid){aplicar(api('POST','/api/despesas',{categoria_id:cid,descricao:$('nd_'+cid+'_d').value,valor:$('nd_'+cid+'_v').value}));}
function editDesp(id,campo,val){aplicar(api('PUT','/api/despesas/'+id,{[campo]:val}));}
function delDesp(id){if(confirm('Excluir este lançamento?'))aplicar(api('DELETE','/api/despesas/'+id));}
async function aplicarReserva(){
 const j=await api('POST','/api/levar-reserva',{});
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 if(j.estado)render(j.estado);
 toast(j.lancado?'Levado para a Reserva de Emergência: '+fmt(j.valor):(j.mensagem||'Nada a levar.'), !j.lancado);}
async function fazerBackup(){const j=await api('POST','/api/backup');if(j&&j.arquivo)toast('Backup salvo: '+j.arquivo);else if(j&&j.erro)toast(j.erro,true);}

// ---- pessoa jurídica (PJ) ----
let PJ=null,MES=null;
const fmtCNPJ=d=>String(d||'').replace(/^(\d{2})(\d{3})(\d{3})(\d{4})(\d{2})$/,'$1.$2.$3/$4-$5');
const somenteDig=s=>String(s||'').replace(/\D/g,'');
function mesAtual(){const d=new Date();return d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0');}
function abrirPJ(mes){
 const m=mes||MES||mesAtual();
 api('GET','/api/pj?mes='+encodeURIComponent(m)).then(j=>{
  if(!j)return; if(j.erro){toast(j.erro,true);return;}
  mostrar('appPJ'); renderPJ(j);});}
function voltarPF(){mostrar('app');}
function renderPJ(s){
 PJ=s; MES=s.mes;
 const e=s.empresa||{};
 $('pj_nome_emp').textContent=e.razao_social?e.razao_social:'sem empresa cadastrada';
 $('pj_sem_empresa').classList.toggle('hide',!!s.empresa);
 $('pj_cnpj').value=e.cnpj?fmtCNPJ(e.cnpj):'';
 $('pj_razao').value=e.razao_social||'';
 $('pj_fantasia').value=e.nome_fantasia||'';
 $('pj_uf').value=e.uf||'';
 $('pj_mun').value=e.municipio||'';
 $('pj_cnae').value=e.cnae||'';
 $('pj_cnae_desc').value=e.cnae_descricao||'';
 $('pj_porte').value=e.porte||'';
 $('pj_situacao').value=e.situacao||'';
 $('pj_seg').value=e.segmento||'Serviços';
 $('pj_mes').value=s.mes;
 $('pj_meta').value=dec(s.faturamento.meta);
 $('pj_real').value=dec(s.faturamento.real);
 $('pj_grupo').innerHTML='<option value="">Escolha o grupo</option>'+s.grupos.map(g=>`<option>${esc(g.nome)}</option>`).join('');
 const f=s.faturamento,r=s.resumo,m=s.margem,iss=s.iss;
 const varTxt=f.variacao_pct===null?'—':((f.variacao_pct>=0?'+':'')+dec(f.variacao_pct)+'%');
 $('pj_kpis').innerHTML=`
  <div class="kpi"><small>Faturamento real</small><b>${fmt(f.real)}</b><small>vs meta: <span class="${f.diferenca>=0?'pos':'neg'}">${varTxt}</span></small></div>
  <div class="kpi"><small>Margem projetada</small><b class="${m.pct>=0?'pos':'neg'}">${dec(m.pct)}%</b><small>${fmt(m.valor)} no mês</small></div>
  <div class="kpi"><small>${r.sobra_real>=0?'Sobra real':'Déficit real'}</small><b class="${r.sobra_real>=0?'pos':'neg'}">${fmt(r.sobra_real)}</b></div>`;
 let h=`<div class="alerta ${iss.confirmado?'ok':'aviso'}">ISS de ${dec(iss.pct)}%${iss.confirmado?` (alíquota máxima de ${esc(iss.municipio)}, conferida na lei municipal)`:` (teto nacional: a tabela de ${esc(iss.municipio||'sua cidade')} não foi conferida. Confirme a alíquota).`}</div>`;
 if(s.regime&&s.regime.codigo==='simples'){h+=`<div class="alerta aviso"><b>Simples Nacional: o DAS foi o único tributo considerado (${dec(s.regime.simples_efetiva||0)}% da receita, alíquota efetiva).</b><br>A margem não considera o fator R, a distribuição de lucros nem a retirada do sócio além do pró-labore lançado. Confira com o contador antes de decidir com este número.</div>`;}
 if(s.regime&&s.regime.codigo==='presumido'&&s.regime.acima_limite){h+=`<div class="alerta aviso"><b>Receita anual acima de R$ 5 milhões: o acréscimo de 10% na presunção (${dec(s.regime.acrescimo_pct)}%) foi aplicado sobre a parte acima do limite.</b><br>O acréscimo depende da receita anual informada. Se a receita do ano fechar abaixo de R$ 5 milhões, o imposto dos trimestres que passaram do limite precisa ser recalculado. O app não faz esse recálculo; confira com o contador.</div>`;}
 if(s.regime&&s.regime.codigo==='real'){h+=`<div class="alerta aviso"><b>Lucro real: IRPJ e CSLL sobre o lucro de ${fmt(s.lucro_real.base)} (origem: ${s.lucro_real.origem==='informado'?'informado pelo usuário':'planilha: meta menos custos'}).</b><br>PIS e COFINS aqui são os não cumulativos (1,65% e 7,6%). Os créditos sobre compras ainda não são descontados, então o resultado pode ficar abaixo do real.</div>`;}
 if(r.sem_meta){h+=`<div class="alerta aviso">Informe a meta de faturamento do mês para ver a margem.</div>`;}
 else if(m.situacao==='prejuizo'){h+=`<div class="alerta ruim"><b>Com estes percentuais, a empresa opera com prejuízo projetado de ${dec(-m.pct)}% da receita (${fmt(-m.valor)} por mês).</b><br>Os itens de maior peso estão na DRE abaixo. Revise o que for editável ou a meta de faturamento.</div>`;}
 else if(m.pct<5){h+=`<div class="alerta aviso"><b>Margem espremida: ${dec(m.pct)}% da receita (${fmt(m.valor)} por mês).</b><br>Um aumento pequeno de custo pode levar a empresa ao prejuízo.</div>`;}
 else{h+=`<div class="alerta ok"><b>Margem projetada de ${dec(m.pct)}% (${fmt(m.valor)} por mês).</b></div>`;}
 if(!r.sem_meta&&f.real>0&&r.despesas_realizadas===0){h+=`<div class="alerta aviso">Lance os custos realizados do mês para ver o resultado real. Hoje nenhum custo foi lançado.</div>`;}
 else if(!r.sem_meta&&r.sobra_real<0){h+=`<div class="alerta ruim"><b>Déficit real no mês: os custos lançados superam o faturamento real em ${fmt(-r.sobra_real)}.</b></div>`;}
 $('pj_alertas').innerHTML=h;
 let rows='';
 for(const g of s.grupos){
  rows+=`<tr class="cat"><td>${esc(g.nome)}</td><td class="n">${dec(g.pct)}%</td><td class="n">${fmt(g.sugerido)}</td><td class="n"><input style="width:120px;text-align:right" value="${dec(g.realizado)}" onchange="editRealGrupo('${esc(g.nome)}',this.value)" title="Digite o quanto gastou neste grupo"></td><td class="n ${g.diferenca>=0?'pos':'neg'}">${fmt(g.diferenca)}</td><td></td></tr>`;
  for(const it of g.itens){
   const enc=encodeURIComponent(it.chave);
   rows+=`<tr class="sub"><td>${esc(it.nome)}${it.editado?' <small style="color:var(--ouro)">(editado)</small>':''}</td>`+
    `<td class="n"><input style="width:80px;text-align:right" value="${dec(it.pct)}" onchange="editPct('${enc}',this.value)"></td>`+
    `<td class="n">${fmt(it.sugerido)}</td><td></td><td></td>`+
    `<td>${it.editado?`<button class="sec" title="Voltar ao padrão (${dec(it.padrao)}%)" onclick="resetPct('${enc}')">↺</button>`:''}</td></tr>`;
  }
  for(const l of g.lancamentos){rows+=`<tr class="sub"><td>↳ ${esc(l.item)}</td><td></td><td></td><td class="n">${fmt(l.valor)}</td><td></td><td><button class="sec" title="Excluir lançamento" onclick="apagarCusto(${l.id})">✕</button></td></tr>`;}
 }
 rows+=`<tr class="cat"><td>Margem operacional (ajuste para fechar 100%)</td><td class="n ${m.pct>=0?'pos':'neg'}">${dec(m.pct)}%</td><td class="n">${fmt(m.valor)}</td><td></td><td></td><td></td></tr>`;
 $('pj_dre').innerHTML=rows;
 $('pj_meses').innerHTML=s.meses.map(x=>{
   const d=x.real-x.meta; const sel=x.mes===s.mes?' style="background:#1d2431;cursor:pointer"':' style="cursor:pointer"';
   return `<tr${sel}><td><a href="#" onclick="abrirPJ('${x.mes}');return false;" style="color:var(--ouro)">${x.mes}</a></td>`+
    `<td class="n"><input style="width:120px;text-align:right" value="${dec(x.meta)}" onchange="editMesHist('${x.mes}','meta',this.value)"></td>`+
    `<td class="n"><input style="width:120px;text-align:right" value="${dec(x.real)}" onchange="editMesHist('${x.mes}','real',this.value)"></td>`+
    `<td class="n ${d>=0?'pos':'neg'}">${(x.meta||x.real)?fmt(d):'—'}</td></tr>`;}).join('');
}
async function editPct(enc,val){
 const j=await api('PUT','/api/pj/percentuais',{chave:decodeURIComponent(enc),pct:val});
 if(!j)return; if(j.erro){toast(j.erro,true);return;} abrirPJ(MES);}
async function resetPct(enc){
 const j=await api('DELETE','/api/pj/percentuais/'+enc);
 if(!j)return; if(j.erro){toast(j.erro,true);return;} abrirPJ(MES);}
async function editMesHist(mes,campo,val){
 const atual=(PJ.meses||[]).find(x=>x.mes===mes)||{meta:0,real:0};
 const corpo={mes:mes,meta_faturamento:campo==='meta'?val:atual.meta,faturamento_real:campo==='real'?val:atual.real,
  empresa_id:PJ&&PJ.empresa?PJ.empresa.id:null};
 const j=await api('PUT','/api/pj/mes',corpo);
 if(!j)return; if(j.erro){toast(j.erro,true);return;} abrirPJ(MES);}
async function editRealGrupo(grupo,val){
 const j=await api('PUT','/api/pj/grupo-realizado',{mes:MES,grupo:grupo,realizado:val,empresa_id:PJ&&PJ.empresa?PJ.empresa.id:null});
 if(!j)return; if(j.erro){toast(j.erro,true);return;} abrirPJ(MES);}
async function salvarEmpresa(){
 const corpo={cnpj:somenteDig(v('pj_cnpj')),razao_social:v('pj_razao'),nome_fantasia:v('pj_fantasia'),uf:v('pj_uf'),
  municipio:v('pj_mun'),cnae:somenteDig(v('pj_cnae')),cnae_descricao:v('pj_cnae_desc'),porte:v('pj_porte'),
  situacao:v('pj_situacao'),segmento:v('pj_seg')};
 const j=await api('PUT','/api/pj/empresa',corpo);
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 toast('Empresa salva.'); abrirPJ(MES);}
async function consultarCNPJ(){
 const c=somenteDig(v('pj_cnpj'));
 if(c.length!==14){toast('Digite os 14 números do CNPJ.',true);return;}
 const j=await api('GET','/api/pj/cnpj/'+c);
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 $('pj_cnpj').value=fmtCNPJ(j.cnpj); $('pj_razao').value=j.razao_social; $('pj_fantasia').value=j.nome_fantasia;
 $('pj_uf').value=j.uf; $('pj_mun').value=j.municipio; $('pj_cnae').value=j.cnae; $('pj_cnae_desc').value=j.cnae_descricao;
 $('pj_porte').value=j.porte; $('pj_situacao').value=j.situacao;
 toast('Dados da Receita carregados. Confira e clique em Salvar empresa.');}
async function salvarMes(){
 if(!PJ||!PJ.empresa){toast('Cadastre a empresa antes de lançar faturamento (use o formulário ao lado).',true);return;}
 const j=await api('PUT','/api/pj/mes',{mes:MES,meta_faturamento:v('pj_meta'),faturamento_real:v('pj_real'),empresa_id:PJ.empresa.id});
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 toast('Faturamento salvo.'); abrirPJ(MES);}
async function lancarCusto(){
 if(!PJ||!PJ.empresa){toast('Cadastre a empresa antes de lançar custos (use o formulário ao lado).',true);return;}
 if(!v('pj_grupo')){toast('Escolha o grupo do custo antes de lançar.',true);return;}
 const j=await api('POST','/api/pj/custos',{mes:MES,grupo:v('pj_grupo'),item:v('pj_item'),valor:v('pj_valor')});
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 $('pj_item').value='';$('pj_valor').value=''; toast('Custo lançado.'); abrirPJ(MES);}
function apagarCusto(id){
 if(!confirm('Excluir este lançamento?'))return;
 api('DELETE','/api/pj/custos/'+id).then(j=>{if(!j)return;if(j.erro){toast(j.erro,true);return;}abrirPJ(MES);});}
async function simular(){
 const j=await api('POST','/api/financiamento/simular',{tipo:v('fin_tipo'),valor:v('fin_valor'),prazo_meses:v('fin_prazo'),taxa:v('fin_taxa'),unidade:v('fin_unid')});
 if(!j)return; if(j.erro){toast(j.erro,true);return;}
 window._parcela=j.parcela; window._tipoFin=j.tipo;
 $('fin_res').innerHTML=`<div class="kpis" style="margin-top:12px;grid-template-columns:1fr 1fr"><div class="kpi"><small>Parcela</small><b>${fmt(j.parcela)}</b></div><div class="kpi"><small>Total pago</small><b>${fmt(j.total)}</b></div><div class="kpi"><small>Juros</small><b>${fmt(j.juros)}</b></div><div class="kpi"><small>Taxa</small><b>${dec(j.taxa_am)}% a.m. · ${dec(j.taxa_aa)}% a.a.</b></div></div>
 <button class="sec" onclick="levarParcela()">Levar a parcela para o mês (no grupo escolhido em Lançar custo)</button>`;}
async function levarParcela(){
 if(!v('pj_grupo')){toast('Escolha o grupo do custo acima, depois clique em levar a parcela.',true);return;}
 const j=await api('POST','/api/pj/custos',{mes:MES,grupo:v('pj_grupo'),item:'Parcela: '+window._tipoFin,valor:window._parcela});
 if(!j)return; if(j.erro){toast(j.erro,true);return;} toast('Parcela lançada no mês.'); abrirPJ(MES);}

// ---- inicialização: link de redefinição ou sessão existente ----
(async function init(){
 const tok=new URLSearchParams(location.search).get('redefinir');
 if(tok){mostrar('entrada');modo('esqueci');$('f_esqueci').classList.add('hide');$('f_redefinir').classList.remove('hide');$('f_entrar').classList.add('hide');$('f_criar').classList.add('hide');return;}
 const j=await fetch('/api/eu',{credentials:'same-origin'}).then(r=>r.ok?r.json():null).catch(()=>null);
 if(j&&j.nome){iniciarApp(j.nome);}else{mostrar('entrada');modo('entrar');}
})();
</script></body></html>
"""


# ---------- servidor HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "ARKUS"

    def log_message(self, *args):
        pass

    def _headers_seguranca(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data:; frame-ancestors 'none'")

    def _send(self, code, corpo, ctype="application/json; charset=utf-8", extra=None):
        data = corpo if isinstance(corpo, bytes) else json.dumps(corpo, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self._headers_seguranca()
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            # O cliente fechou a conexão antes da resposta: é normal, não é erro do servidor.
            pass

    def _corpo(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 64 * 1024:
            raise ValueError("requisição grande demais")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            d = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("dados inválidos")
        if not isinstance(d, dict):
            raise ValueError("dados inválidos")
        return d

    def _token(self):
        for par in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = par.strip().partition("=")
            if k == "arkus_sid":
                return v
        return ""

    def _despachar(self, metodo):
        caminho = self.path.split("?")[0]
        rota_ok = None
        for m, rx, fn, publica in ROUTES:
            mm = rx.match(caminho)
            if mm:
                if m == metodo:
                    rota_ok = (fn, publica, mm.groups())
                    break
                rota_ok = "metodo"
        if rota_ok is None:
            return self._send(404, {"erro": "rota não encontrada"})
        if rota_ok == "metodo":
            return self._send(405, {"erro": "método não permitido"})
        fn, publica, grupos = rota_ok
        uid = None
        if not publica:
            uid = usuario_da_sessao(self._token())
            if uid is None:
                return self._send(401, {"erro": "Sessão expirada. Entre novamente."})
        try:
            if metodo in ("POST", "PUT"):
                d = self._corpo()
            else:  # GET: parâmetros da URL (ex.: ?mes=2026-11) chegam como dicionário
                d = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            if metodo == "POST" and "_token" not in d:
                d["_token"] = self._token()
            resultado = fn(d, uid, *grupos) if grupos else fn(d, uid)
        except ValueError as e:
            return self._send(400, {"erro": str(e)})
        except PermissionError as e:
            return self._send(401, {"erro": str(e)})
        except Bloqueio as e:
            return self._send(429, {"erro": str(e)})
        except LookupError as e:
            return self._send(404, {"erro": str(e)})
        except Exception:
            return self._send(500, {"erro": "erro interno; nada foi alterado"})
        codigo, corpo, *resto = resultado
        return self._send(codigo, corpo, extra=resto[0] if resto else None)

    def _pagina(self):
        caminho = self.path.split("?")[0]
        if caminho in ("/", "/index.html"):
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if caminho == "/saude":
            return self._send(200, {"ok": True, "email": EMAIL_CONFIGURADO})
        if caminho == "/logo.png":
            arq = os.path.join(APP_DIR, "logo.png")
            if not os.path.isfile(arq):
                return self._send(404, {"erro": "logo não encontrado"})
            with open(arq, "rb") as f:
                return self._send(200, f.read(), "image/png")
        return None

    def do_GET(self):
        if self._pagina() is None:
            self._despachar("GET")

    def do_POST(self):
        self._despachar("POST")

    def do_PUT(self):
        self._despachar("PUT")

    def do_DELETE(self):
        self._despachar("DELETE")


if __name__ == "__main__":
    # backup ANTES de qualquer alteração de esquema: se a migração falhar, o banco de antes fica guardado
    if os.path.exists(DB):
        print(f"Backup antes da migração: {fazer_backup()}")
    init_db()
    print(f"Backup inicial: {fazer_backup()}")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"ARKUS-Finanças rodando em {PUBLIC_URL}  (Ctrl+C para sair)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
