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
        vinc = c.execute("SELECT id, usuario_id FROM of_vinculos WHERE link_id=?", (link_id,)).fetchone()
    resultado_importacao = None
    # aviso de transações de um vínculo conhecido: importa. A conta vem do VÍNCULO, não do aviso.
    if vinc and str(d.get("webhook_type", "")).upper() == "TRANSACTIONS":
        try:
            cfg = bm.configuracao()
            if cfg["configurada"]:
                lancs = bm.busca_recurso(cfg, "transactions", link_id)
                with conn() as c:
                    resultado_importacao = importa_lancamentos(c, vinc["usuario_id"], vinc["id"], lancs)
        except Exception as e:
            # falha de busca ou de gravação não pode fazer a Belvo reenviar: registra e responde 200
            resultado_importacao = {"erro": type(e).__name__}
    resposta = {"ok": True, "vinculo_conhecido": bool(vinc)}
    if resultado_importacao is not None:
        resposta["importacao"] = resultado_importacao
    return 200, resposta


def importa_lancamentos(conn_, uid, vinculo, lancamentos):
    """Grava os lançamentos da Belvo na conta dona do vínculo.
    - só SAÍDAS (OUTFLOW) entram no orçamento; entradas são ignoradas e contadas;
    - o id da Belvo é único: lançamento já importado não entra de novo;
    - a categoria vem das regras; sem regra, fica na fila de não classificados;
    - o mês é o da data do lançamento (value_date)."""
    regras = [(r["palavra"], r["categoria_nome"]) for r in conn_.execute(
        "SELECT palavra, categoria_nome FROM of_regras WHERE usuario_id=?", (uid,))]
    resumo = {"importados": 0, "classificados": 0, "na_fila": 0, "repetidos": 0, "entradas_ignoradas": 0, "invalidos": 0}
    for item in lancamentos:
        id_belvo = str(item.get("id", ""))
        data = str(item.get("value_date") or "")[:10]
        descricao = str(item.get("description") or "")[:200]
        tipo = item.get("type")
        try:
            valor = float(item.get("amount"))
        except (TypeError, ValueError):
            resumo["invalidos"] += 1
            continue
        if not id_belvo or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data) or valor < 0:
            resumo["invalidos"] += 1
            continue
        if tipo != "OUTFLOW":
            resumo["entradas_ignoradas"] += 1
            continue
        if conn_.execute("SELECT 1 FROM of_lancamentos WHERE id_belvo=?", (id_belvo,)).fetchone():
            resumo["repetidos"] += 1
            continue
        mes = data[:7]
        nome_cat = classifica_descricao(descricao, regras)
        # a categoria é a do MÊS do lançamento: se o mês não tem essa categoria, vai para a fila
        cat = None
        if nome_cat is not None:
            r_cat = conn_.execute("SELECT id FROM categorias WHERE usuario_id=? AND mes=? AND nome=?",
                                  (uid, mes, nome_cat)).fetchone()
            cat = r_cat["id"] if r_cat else None
        despesa_id = None
        if cat is not None:
            cur = conn_.execute("INSERT INTO despesas (usuario_id, mes, categoria_id, descricao, valor, criado_em) "
                                "VALUES (?,?,?,?,?,?)",
                                (uid, mes, cat, f"[banco] {descricao}"[:80], valor, iso(agora())))
            despesa_id = cur.lastrowid
            resumo["classificados"] += 1
        else:
            resumo["na_fila"] += 1
        conn_.execute("INSERT INTO of_lancamentos (usuario_id, vinculo_id, id_belvo, data, descricao, valor, mes, "
                      "despesa_id, importado_em) VALUES (?,?,?,?,?,?,?,?,?)",
                      (uid, vinculo, id_belvo, data, descricao, valor, mes, despesa_id, iso(agora())))
        resumo["importados"] += 1
    return resumo


# -- fila de lançamentos do banco e regras de classificação --
@rota("GET", r"/api/of/fila")
def _of_fila(d, uid):
    """Lançamentos do banco que ainda não têm despesa ligada (situação calculada, não gravada)."""
    with conn() as c:
        linhas = [dict(x) for x in c.execute(
            "SELECT id, id_belvo, data, descricao, valor, mes FROM of_lancamentos "
            "WHERE usuario_id=? AND despesa_id IS NULL ORDER BY data DESC, id DESC", (uid,))]
        cats = [dict(x) for x in c.execute("SELECT id, mes, nome FROM categorias WHERE usuario_id=? ORDER BY mes, ordem, id", (uid,))]
    return 200, {"fila": linhas, "categorias": cats}


@rota("POST", r"/api/of/fila/(\d+)/classificar")
def _of_classificar(d, uid, lid):
    """Classifica um lançamento na categoria escolhida. A categoria tem de ser do MÊS do lançamento,
    e o valor vem do banco (não do navegador). Só funciona se o lançamento ainda não tem despesa."""
    lid = inteiro(lid, "Lançamento")
    cid = inteiro(d.get("categoria_id"), "Categoria")
    with conn() as c:
        lanc = c.execute("SELECT id, mes, descricao, valor, despesa_id FROM of_lancamentos WHERE id=? AND usuario_id=?",
                         (lid, uid)).fetchone()
        if lanc is None:
            raise LookupError("lançamento não encontrado")
        if lanc["despesa_id"] is not None:
            raise ValueError("este lançamento já está classificado")
        cat = c.execute("SELECT id FROM categorias WHERE id=? AND usuario_id=? AND mes=?",
                        (cid, uid, lanc["mes"])).fetchone()
        if cat is None:
            raise ValueError("a categoria precisa existir no mês do lançamento")
        cur = c.execute("INSERT INTO despesas (usuario_id, mes, categoria_id, descricao, valor, criado_em) VALUES (?,?,?,?,?,?)",
                        (uid, lanc["mes"], cid, f"[banco] {lanc['descricao']}"[:80], lanc["valor"], iso(agora())))
        c.execute("UPDATE of_lancamentos SET despesa_id=? WHERE id=? AND usuario_id=?", (cur.lastrowid, lid, uid))
    disparar_alertas(uid)
    return 200, estado(uid, lanc["mes"])


@rota("GET", r"/api/of/regras")
def _of_regras(d, uid):
    with conn() as c:
        return 200, {"regras": [dict(x) for x in c.execute(
            "SELECT id, palavra, categoria_nome FROM of_regras WHERE usuario_id=? ORDER BY palavra", (uid,))]}


@rota("POST", r"/api/of/regras")
def _of_regra_nova(d, uid):
    palavra = txt(d.get("palavra"), "Palavra-chave", 40).strip().upper()
    nome = txt(d.get("categoria_nome"), "Categoria", 60)
    if len(palavra) < 3:
        raise ValueError("A palavra-chave precisa ter pelo menos 3 letras")
    with conn() as c:
        try:
            c.execute("INSERT INTO of_regras (usuario_id, palavra, categoria_nome, criado_em) VALUES (?,?,?,?)",
                      (uid, palavra, nome, iso(agora())))
        except sqlite3.IntegrityError:
            raise ValueError("já existe uma regra com esta palavra-chave")
    return 201, {"ok": True}


@rota("DELETE", r"/api/of/regras/(\d+)")
def _of_regra_apaga(d, uid, rid):
    rid = inteiro(rid, "Regra")
    with conn() as c:
        if c.execute("DELETE FROM of_regras WHERE id=? AND usuario_id=?", (rid, uid)).rowcount == 0:
            raise LookupError("regra não encontrada")
    return 200, {"ok": True}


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
                ds = [dict(x) for x in c.execute(
                    "SELECT descricao, valor, criado_em FROM despesas WHERE categoria_id=? AND usuario_id=? AND mes=? ORDER BY id",
                    (row["id"], uid, m))]
                cats.append({"nome": row["nome"], "percentual": row["pct"], "lancamentos": ds})
            orcamento_mes.append({"mes": m, "receitas": dict(r), "categorias": cats})
    with conn() as c:
        emp_todas = [dict(x) for x in c.execute("SELECT * FROM empresas WHERE usuario_id=? ORDER BY id", (uid,))]
        pj_meses = [dict(x) for x in c.execute(
            "SELECT empresa_id, mes, meta_faturamento, faturamento_real FROM pj_meses WHERE usuario_id=? ORDER BY mes", (uid,))]
        pj_custos = [dict(x) for x in c.execute(
            "SELECT empresa_id, mes, grupo, item, valor FROM pj_custos WHERE usuario_id=? ORDER BY id", (uid,))]
    with conn() as c:
        # lançamentos que vieram do banco e as regras de classificação: dado pessoal, sai na exportação.
        # O id interno da Belvo não sai (é identificador técnico, não dado da pessoa).
        banco_lancamentos = [dict(x) for x in c.execute(
            "SELECT data, descricao, valor, mes, CASE WHEN despesa_id IS NULL THEN 'na fila' ELSE 'classificado' END AS situacao "
            "FROM of_lancamentos WHERE usuario_id=? ORDER BY data, id", (uid,))]
        banco_regras = [dict(x) for x in c.execute(
            "SELECT palavra, categoria_nome FROM of_regras WHERE usuario_id=? ORDER BY palavra", (uid,))]
    dados = {"gerado_em": iso(agora()), "conta": dict(u), "orcamento_por_mes": orcamento_mes,
             "empresas": emp_todas, "pj_meses": pj_meses, "pj_custos": pj_custos,
             "pj_percentuais": _pj_pct_export(uid),
             "banco_lancamentos": banco_lancamentos, "banco_regras": banco_regras}
    return 200, dados, {"Content-Disposition": 'attachment; filename="arkus-meus-dados.json"'}


# -- orçamento: todas as operações filtram pelo usuário logado --
@rota("GET", r"/api/estado")
def _get_estado(d, uid):
    return 200, estado(uid, mes_do(d))


@rota("PUT", r"/api/receitas")
def _put_receitas(d, uid):
    mes = mes_do(d)
    with conn() as c:
        atual = _receita(c, uid, mes)
        s = money(d["salario"], "Salário / Renda") if "salario" in d else atual["salario"]
        o = money(d["outras"], "Outras Rendas") if "outras" in d else atual["outras"]
        i = money(d["investimentos"], "Investimentos") if "investimentos" in d else atual["investimentos"]
        # só o mês pedido: a linha do mês é criada se ainda não existir (o UPDATE sem mês atingiria todos)
        c.execute("INSERT INTO receitas (usuario_id, mes, salario, outras, investimentos) VALUES (?,?,?,?,?) "
                  "ON CONFLICT(usuario_id, mes) DO UPDATE SET salario=excluded.salario, outras=excluded.outras, "
                  "investimentos=excluded.investimentos", (uid, mes, s, o, i))
    disparar_alertas(uid)
    return 200, estado(uid, mes)


@rota("POST", r"/api/categorias")
def _post_categoria(d, uid):
    nome = txt(d.get("nome"), "Nome da categoria", 60)
    pct = money(d.get("pct", 0), "Percentual", 0, 100)
    mes = mes_do(d)
    with conn() as c:
        ordem = c.execute("SELECT COALESCE(MAX(ordem), -1) + 1 FROM categorias WHERE usuario_id=? AND mes=?",
                          (uid, mes)).fetchone()[0]
        c.execute("INSERT INTO categorias (usuario_id, mes, nome, pct, ordem) VALUES (?,?,?,?,?)",
                  (uid, mes, nome, pct, ordem))
    disparar_alertas(uid)
    return 201, estado(uid, mes)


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
            mes_cat = c.execute("SELECT mes FROM categorias WHERE id=? AND usuario_id=?", (cid, uid)).fetchone()["mes"]
            rec = c.execute("SELECT salario + outras AS rec FROM receitas WHERE usuario_id=? AND mes=?",
                            (uid, mes_cat)).fetchone()
            rec = rec["rec"] if rec else 0
            if rec <= 0:
                raise ValueError("Informe a receita do mês antes de definir valores sugeridos")
            pct_calc = valor / rec * 100
            if pct_calc > 100:
                raise ValueError("O valor sugerido não pode ser maior que a receita do mês")
            c.execute("UPDATE categorias SET pct=? WHERE id=? AND usuario_id=?", (round(pct_calc, 2), cid, uid))
        if "pct" in d:
            c.execute("UPDATE categorias SET pct=? WHERE id=? AND usuario_id=?",
                      (money(d["pct"], "Percentual", 0, 100), cid, uid))
    disparar_alertas(uid)
    return 200, estado(uid)


@rota("DELETE", r"/api/categorias/(\d+)")
def _del_categoria(d, uid, cid):
    cid = inteiro(cid, "Categoria")
    with conn() as c:
        if c.execute("DELETE FROM categorias WHERE id=? AND usuario_id=?", (cid, uid)).rowcount == 0:
            raise LookupError("categoria não encontrada")
    disparar_alertas(uid)
    return 200, estado(uid)


@rota("POST", r"/api/despesas")
def _post_despesa(d, uid):
    cid = inteiro(d.get("categoria_id"), "Categoria")
    desc = txt(d.get("descricao"), "Descrição", 80)
    valor = money(d.get("valor"), "Valor")
    mes = mes_do(d)
    with conn() as c:
        # a categoria precisa ser deste mês: um lançamento nunca cai no mês de outra categoria
        if not c.execute("SELECT 1 FROM categorias WHERE id=? AND usuario_id=? AND mes=?", (cid, uid, mes)).fetchone():
            raise LookupError("categoria não encontrada neste mês")
        cur = c.execute("INSERT INTO despesas (usuario_id, mes, categoria_id, descricao, valor, criado_em) VALUES (?,?,?,?,?,?)",
                        (uid, mes, cid, desc, valor, iso(agora())))
        registrar_acao(c, uid, "criar", None, {"id": cur.lastrowid, "mes": mes, "categoria_id": cid, "descricao": desc,
                                               "valor": valor, "criado_em": iso(agora())})
    disparar_alertas(uid)
    return 201, estado(uid, mes)


def _despesa_do_usuario(c, uid, did):
    if not c.execute("SELECT 1 FROM despesas WHERE id=? AND usuario_id=?", (did, uid)).fetchone():
        raise LookupError("lançamento não encontrado")


@rota("PUT", r"/api/despesas/(\d+)")
def _put_despesa(d, uid, did):
    did = inteiro(did, "Lançamento")
    with conn() as c:
        _despesa_do_usuario(c, uid, did)
        antes = dict(c.execute("SELECT id, mes, categoria_id, descricao, valor, criado_em FROM despesas WHERE id=? AND usuario_id=?",
                               (did, uid)).fetchone())
        if "descricao" in d:
            c.execute("UPDATE despesas SET descricao=? WHERE id=? AND usuario_id=?",
                      (txt(d["descricao"], "Descrição", 80), did, uid))
        if "valor" in d:
            c.execute("UPDATE despesas SET valor=? WHERE id=? AND usuario_id=?",
                      (money(d["valor"], "Valor"), did, uid))
        depois = dict(c.execute("SELECT id, mes, categoria_id, descricao, valor, criado_em FROM despesas WHERE id=? AND usuario_id=?",
                                (did, uid)).fetchone())
        registrar_acao(c, uid, "editar", antes, depois)
    disparar_alertas(uid)
    return 200, estado(uid)


@rota("DELETE", r"/api/despesas/(\d+)")
def _del_despesa(d, uid, did):
    did = inteiro(did, "Lançamento")
    with conn() as c:
        linha = c.execute("SELECT id, mes, categoria_id, descricao, valor, criado_em FROM despesas WHERE id=? AND usuario_id=?",
                          (did, uid)).fetchone()
        if linha is None:
            raise LookupError("lançamento não encontrado")
        c.execute("DELETE FROM despesas WHERE id=? AND usuario_id=?", (did, uid))
        registrar_acao(c, uid, "excluir", dict(linha), None)
    disparar_alertas(uid)
    return 200, estado(uid)


@rota("POST", r"/api/desfazer")
def _desfazer(d, uid):
    """Desfaz a última ação de lançamento da conta, uma única vez. Depois de desfeita, a ação some:
    um segundo pedido responde que não há o que desfazer."""
    with conn() as c:
        r = c.execute("SELECT tipo, dados FROM ultima_acao WHERE usuario_id=?", (uid,)).fetchone()
        if r is None:
            raise ValueError("Não há nenhuma ação para desfazer.")
        dados = json.loads(r["dados"])
        tipo, antes, depois = r["tipo"], dados.get("antes"), dados.get("depois")
        if tipo == "criar":
            # desfazer uma criação: apaga o lançamento criado, se ainda existir
            c.execute("DELETE FROM despesas WHERE id=? AND usuario_id=?", (depois["id"], uid))
        elif tipo == "excluir":
            # desfazer uma exclusão: recria a mesma linha (mesmo id) se o id ainda estiver livre
            if c.execute("SELECT 1 FROM despesas WHERE id=?", (antes["id"],)).fetchone():
                raise ValueError("Não foi possível desfazer: esse lançamento já existe de novo.")
            c.execute("INSERT INTO despesas (id, usuario_id, mes, categoria_id, descricao, valor, criado_em) VALUES (?,?,?,?,?,?,?)",
                      (antes["id"], uid, antes.get("mes") or mes_corrente(), antes["categoria_id"], antes["descricao"],
                       antes["valor"], antes["criado_em"]))
        elif tipo == "editar":
            # desfazer uma edição: volta descrição e valor ao estado anterior, se a linha ainda existir
            if not c.execute("SELECT 1 FROM despesas WHERE id=? AND usuario_id=?", (antes["id"], uid)).fetchone():
                raise ValueError("Não foi possível desfazer: o lançamento não existe mais.")
            c.execute("UPDATE despesas SET descricao=?, valor=? WHERE id=? AND usuario_id=?",
                      (antes["descricao"], antes["valor"], antes["id"], uid))
        else:
            raise ValueError("Tipo de ação desconhecido.")
        c.execute("DELETE FROM ultima_acao WHERE usuario_id=?", (uid,))
    mes_acao = (antes or depois or {}).get("mes") or mes_corrente()
    disparar_alertas(uid)
    return 200, {"desfeito": tipo, "estado": estado(uid, mes_acao)}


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
    disparar_alertas(uid)
    return 200, estado(uid)


@rota("POST", r"/api/levar-reserva")
def _levar_reserva(d, uid):
    """Leva a sobra do mês para a Reserva de Emergência. O valor é calculado aqui, no momento do pedido,
    no mês pedido, e nunca passa da falta da reserva. Um segundo pedido, sem sobra nova, não lança nada."""
    mes = mes_do(d)
    with conn() as c:
        est = estado(uid, mes)
        r = est["resumo"]
        if r["reserva_id"] is None:
            raise ValueError("Crie uma categoria de Reserva de Emergência para receber a sobra.")
        valor = round(min(max(r["saldo"], 0.0), r["reserva_falta"]), 2)
        if valor <= 0:
            return 200, {"lancado": False, "valor": 0.0, "estado": est,
                         "mensagem": "Não há sobra a levar para a reserva neste momento."}
        c.execute("INSERT INTO despesas (usuario_id, mes, categoria_id, descricao, valor, criado_em) VALUES (?,?,?,?,?,?)",
                  (uid, mes, r["reserva_id"], "Sobra do mês para reserva", valor, iso(agora())))
    disparar_alertas(uid)
    return 201, {"lancado": True, "valor": valor, "estado": estado(uid, mes)}


@rota("POST", r"/api/duplicar-mes")
def _duplicar_mes(d, uid):
    """Copia as categorias (nome, percentual, ordem) e a receita de um mês para outro. NÃO copia os
    lançamentos: cada mês começa com o realizado zerado. Recusa se o destino já tem orçamento,
    para nunca sobrescrever o que o usuário já lançou."""
    origem = mes_do({"mes": d.get("origem")})
    destino = mes_valido(d.get("destino"))
    if origem == destino:
        raise ValueError("O mês de destino é o mesmo de origem.")
    with conn() as c:
        ja_tem = c.execute("SELECT COUNT(*) FROM categorias WHERE usuario_id=? AND mes=?", (uid, destino)).fetchone()[0]
        if ja_tem:
            raise ValueError("Esse mês já tem categorias. Escolha um mês vazio para duplicar.")
        cats = c.execute("SELECT nome, pct, ordem FROM categorias WHERE usuario_id=? AND mes=? ORDER BY ordem, id",
                         (uid, origem)).fetchall()
        if not cats:
            raise ValueError("O mês de origem não tem categorias para copiar.")
        rec = c.execute("SELECT salario, outras, investimentos FROM receitas WHERE usuario_id=? AND mes=?",
                        (uid, origem)).fetchone()
        c.execute("INSERT INTO receitas (usuario_id, mes, salario, outras, investimentos) VALUES (?,?,?,?,?) "
                  "ON CONFLICT(usuario_id, mes) DO NOTHING",
                  (uid, destino, rec["salario"] if rec else 0, rec["outras"] if rec else 0,
                   rec["investimentos"] if rec else 0))
        for k in cats:
            c.execute("INSERT INTO categorias (usuario_id, mes, nome, pct, ordem) VALUES (?,?,?,?,?)",
                      (uid, destino, k["nome"], k["pct"], k["ordem"]))
    disparar_alertas(uid)
    return 201, {"copiadas": len(cats), "origem": origem, "destino": destino, "estado": estado(uid, destino)}


@rota("GET", r"/api/indicador")
def _get_indicador(d, uid):
    s = estado(uid)
    return 200, {"indicador": indicador(s), "alertas": alertas_regra(s)}


@rota("GET", r"/api/checkin")
def _get_checkin(d, uid):
    return 200, check_in(estado(uid))


@rota("POST", r"/api/alertas/enviar")
def _post_alertas_enviar(d, uid):
    """Envia por e-mail os alertas novos do mês. Só envia o que ainda não foi enviado neste mês."""
    with conn() as c:
        u = c.execute("SELECT nome, email FROM usuarios WHERE id=?", (uid,)).fetchone()
    s = estado(uid)
    n = enviar_alertas_do_mes(uid, u["email"], u["nome"], s, agora().strftime("%Y-%m"))
    return 200, {"enviados": n, "email_configurado": EMAIL_CONFIGURADO}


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


