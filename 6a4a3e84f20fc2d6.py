"""Belvo (Open Finance): motor de chamadas do servidor. Só biblioteca padrão.

Segredos: secretId e secretPassword ficam em Secret Files do Render (/etc/secrets/<nome>).
Variável de ambiente com o mesmo nome serve de reserva (teste local). Nunca vão para a página.
"""
import base64
import json
import os
import urllib.error
import urllib.request

SECRETS_DIR = os.environ.get("ARKUS_SECRETS_DIR", "/etc/secrets")
HOSTS = {"sandbox": "https://sandbox.belvo.com", "producao": "https://api.belvo.com"}
# ambiente local de teste: só para o servidor de desenvolvimento, nunca escolhido pelo Render
if os.environ.get("ARKUS_BELVO_SIMULADA"):
    HOSTS["local"] = os.environ["ARKUS_BELVO_SIMULADA"].rstrip("/")
SCOPES = "read_institutions,write_links,read_links,read_consents,write_consents,write_consent_callback,delete_consents"
PERMISSIONS = ["REGISTER", "ACCOUNTS", "CREDIT_CARDS", "CREDIT_OPERATIONS"]
FETCH = ["ACCOUNTS", "TRANSACTIONS", "OWNERS", "BILLS", "INVESTMENTS", "INVESTMENT_TRANSACTIONS"]
WIDGET_URL = "https://widget.belvo.io/"


class BelvoErro(Exception):
    def __init__(self, status, corpo):
        super().__init__(f"Belvo respondeu {status}")
        self.status = status
        self.corpo = corpo


def le_segredo(nome):
    """Lê o Secret File do Render; se não existir, usa a variável de ambiente de mesmo nome."""
    caminho = os.path.join(SECRETS_DIR, nome)
    try:
        with open(caminho, encoding="utf-8") as f:
            valor = f.read().strip()
            if valor:
                return valor
    except OSError:
        pass
    return (os.environ.get(nome) or "").strip()


def configuracao():
    """Ambiente e chaves. Sem chave, a Belvo não é usada (a aba mostra 'indisponível')."""
    ambiente = (le_segredo("BELVO_AMBIENTE") or "sandbox").lower()
    if ambiente not in HOSTS or (ambiente == "local" and not os.environ.get("ARKUS_BELVO_SIMULADA")):
        raise ValueError("BELVO_AMBIENTE deve ser 'sandbox' ou 'producao'")
    sid = le_segredo("BELVO_SECRET_ID")
    spw = le_segredo("BELVO_SECRET_PASSWORD")
    return {"host": HOSTS[ambiente], "ambiente": ambiente, "id": sid, "password": spw,
            "configurada": bool(sid and spw)}


def _chamada(cfg, metodo, caminho, corpo=None, timeout=30):
    url = cfg["host"] + caminho
    dados = json.dumps(corpo).encode() if corpo is not None else None
    cred = base64.b64encode(f"{cfg['id']}:{cfg['password']}".encode()).decode()
    req = urllib.request.Request(url, data=dados, method=metodo, headers={
        "Authorization": "Basic " + cred, "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as f:
            txt = f.read()
            return f.status, (json.loads(txt) if txt else {})
    except urllib.error.HTTPError as e:
        txt = e.read()
        try:
            corpo_erro = json.loads(txt) if txt else {}
        except ValueError:
            corpo_erro = {"detalhe": "resposta não JSON"}
        raise BelvoErro(e.code, corpo_erro)


def gera_token_widget(cfg, cpf, nome, url_sucesso, url_saida, url_erro, url_termos, cnpj=None, nome_empresa=None):
    """Token de 10 minutos para abrir o widget. Feito no servidor, com as chaves.
    Pessoa física: só CPF e nome. Empresa: CPF e nome do titular + CNPJ e razão social (a Belvo exige os dois)."""
    corpo = {
        "id": cfg["id"], "password": cfg["password"], "scopes": SCOPES, "stale_in": "300d",
        "fetch_resources": FETCH,
        "widget": {
            "purpose": "Organização do orçamento pessoal e empresarial, com leitura de extrato e saldos.",
            "openfinance_feature": "consent_link_creation",
            "callback_urls": {"success": url_sucesso, "exit": url_saida, "event": url_erro},
            "consent": {"terms_and_conditions_url": url_termos, "permissions": PERMISSIONS,
                        "identification_info": _identificacao(cpf, nome, cnpj, nome_empresa)},
        },
    }
    _, resp = _chamada(cfg, "POST", "/api/token/", corpo)
    token = resp.get("access")
    if not token:
        raise BelvoErro(502, {"detalhe": "a Belvo não devolveu o token de acesso"})
    return token


def _identificacao(cpf, nome, cnpj, nome_empresa):
    """Lista de identificação do consentimento. PF: um CPF. PJ: CPF + CNPJ (somente dígitos)."""
    itens = [{"type": "CPF", "number": cpf, "name": nome}]
    if cnpj:
        if not nome_empresa:
            raise ValueError("Para conta de empresa, informe o nome da empresa (razão social).")
        itens.append({"type": "CNPJ", "number": cnpj, "name": nome_empresa})
    return itens


def url_widget(token, external_id):
    """Endereço do widget com o token. locale=pt é obrigatório para o fluxo brasileiro."""
    from urllib.parse import urlencode
    return WIDGET_URL + "?" + urlencode({"access_token": token, "locale": "pt",
                                          "access_mode": "single", "external_id": external_id})


def detalhe_vinculo(cfg, link_id):
    _, resp = _chamada(cfg, "GET", f"/api/links/{link_id}/")
    return resp


def busca_recurso(cfg, recurso, link_id, limite_paginas=500):
    """GET /api/<recurso>/?link=... seguindo a paginação (next). O sandbox devolve 10 por página."""
    from urllib.parse import urlencode
    itens = []
    caminho = f"/api/{recurso}/?" + urlencode({"link": link_id, "page_size": 100})
    paginas = 0
    while caminho and paginas < limite_paginas:
        _, resp = _chamada(cfg, "GET", caminho)
        itens.extend(resp.get("results", []))
        prox = resp.get("next")
        caminho = None
        if prox:  # 'next' vem como URL completa; usa só o caminho e a query
            from urllib.parse import urlparse
            p = urlparse(prox)
            caminho = p.path + ("?" + p.query if p.query else "")
        paginas += 1
    return itens


def aviso_autorizado(cabecalho_recebido, segredo_esperado):
    """A Belvo não assina os avisos: a única proteção é o cabeçalho Authorization fixo.
    Sem segredo configurado, recusa tudo. Comparação em tempo constante."""
    import hmac
    if not segredo_esperado or not cabecalho_recebido:
        return False
    return hmac.compare_digest(cabecalho_recebido.encode(), segredo_esperado.encode())
