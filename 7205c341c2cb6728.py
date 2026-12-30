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
    dados = {"gerado_em": iso(agora()), "conta": dict(u), "orcamento_por_mes": orcamento_mes,
             "empresas": emp_todas, "pj_meses": pj_meses, "pj_custos": pj_custos,
             "pj_percentuais": _pj_pct_export(uid)}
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


def _carrega_pagina():
    """Interface (HTML, CSS e JS) fica em pagina.html, ao lado do app.py: mudar a tela não exige mexer no servidor."""
    try:
        with open(os.path.join(APP_DIR, "pagina.html"), "r", encoding="utf-8") as f:
            return f.read()
    except OSError:
        return "<!doctype html><meta charset='utf-8'><p>Interface não encontrada (pagina.html). Avise o suporte.</p>"


PAGE = _carrega_pagina()


# ---------- servidor HTTP ----------
TERMOS_HTML = """<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Termos e autorização de dados · ARKUS-Finanças</title>
<style>body{font-family:system-ui,Arial,sans-serif;max-width:720px;margin:32px auto;padding:0 18px;line-height:1.6;color:#1d1d1f}
h1{font-size:22px}h2{font-size:17px;margin-top:26px}.aviso{background:#fff7e6;border:1px solid #f0c36d;padding:12px 14px;border-radius:8px;font-size:14px}
a{color:#0b5cad}</style></head><body>
<h1>Termos e autorização de dados</h1>
<p class="aviso"><b>Rascunho em revisão.</b> Este texto ainda não passou por revisão jurídica. Antes de cobrar por qualquer pacote, deve ser revisto por advogado.</p>

<h2>1. O que é o ARKUS-Finanças</h2>
<p>O ARKUS-Finanças ajuda você a planejar receitas e despesas pessoais ou empresariais. Não somos instituição financeira e não garantimos rentabilidade de investimentos ou taxas de crédito.</p>

<h2>2. Autorização para ler seus dados bancários (Open Finance)</h2>
<p>Se você optar por conectar sua conta bancária, o ARKUS-Finanças pede sua autorização para ler, junto à instituição financeira que você escolher:</p>
<ul><li>dados de contas, saldos e titularidade;</li>
<li>lançamentos (extrato) dos últimos 12 meses.</li></ul>
<p>A finalidade é <b>organizar o seu orçamento</b> dentro do ARKUS-Finanças. Os dados não são usados para outra finalidade sem nova autorização sua.</p>
<p>A conexão é feita pela plataforma Belvo, que se conecta à instituição financeira pelo sistema Open Finance Brasil. <b>O ARKUS-Finanças não recebe sua senha bancária.</b> Você autoriza diretamente na instituição, dentro do widget.</p>

<h2>3. Você decide, e pode mudar de ideia</h2>
<p>A autorização é opcional. Não conectar sua conta não impede o uso do orçamento. Você pode <b>revogar</b> a autorização a qualquer momento, pela própria tela do ARKUS-Finanças, com efeito imediato. A revogação não apaga o registro de quando você autorizou, que fica guardado como prova.</p>

<h2>4. Seus dados pessoais (LGPD)</h2>
<p>Guardamos seu nome, e-mail e CPF para prestar o serviço. Sua senha é guardada apenas em forma protegida (hash). Você pode exportar seus dados e excluir sua conta a qualquer momento, pela tela "Minha conta". Ao excluir a conta, apagamos também os dados de conexão bancária.</p>
<p><b>Prazo de guarda:</b> quando você revoga a autorização de Open Finance, guardamos o registro dela (datas de autorização e de revogação, sem nome, CPF ou e-mail) por <b>2 anos</b> como prova do consentimento. Depois disso, o registro é apagado. Se você excluir sua conta, o registro é apagado junto, com todos os seus outros dados, sem esperar o prazo.</p>

<h2>5. Contato</h2>
<p>Dúvidas sobre estes termos ou sobre seus dados: <a href="mailto:aanjosm@yahoo.com.br">aanjosm@yahoo.com.br</a></p>

<p><a href="/">Voltar ao ARKUS-Finanças</a></p>
</body></html>"""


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
            url_params = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            if metodo in ("POST", "PUT"):
                d = self._corpo()
                # escrita também aceita parâmetros da URL (ex.: ?mes=2026-11); o corpo tem prioridade
                for k, v in url_params.items():
                    d.setdefault(k, v)
            else:  # GET: parâmetros da URL (ex.: ?mes=2026-11) chegam como dicionário
                d = url_params
            if metodo == "POST" and "_token" not in d:
                d["_token"] = self._token()
            if caminho == "/api/of/aviso":  # só a rota de aviso precisa do cabeçalho de autorização da Belvo
                d["__authorization"] = self.headers.get("Authorization") or ""
            if caminho == "/of/retorno":  # o retorno da Belvo vincula a conta da sessão aberta, se houver
                d["__sid"] = self._token()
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
        if caminho == "/termos":
            return self._send(200, TERMOS_HTML.encode("utf-8"), "text/html; charset=utf-8")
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
    # a purga nunca derruba o servidor: se falhar, registra e segue (o site não pode ficar fora do ar por limpeza)
    try:
        print(f"Purga de autorizações revogadas há mais de 2 anos: {purga_autorizacoes_antigas()} apagadas")
    except Exception as e:
        print(f"Purga falhou (o servidor segue no ar): {type(e).__name__}: {e}")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"ARKUS-Finanças rodando em {PUBLIC_URL}  (Ctrl+C para sair)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
