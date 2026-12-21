# ARKUS-Finanças: imagem mínima (só biblioteca padrão do Python, sem dependências).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    ARKUS_HOST=0.0.0.0 \
    ARKUS_DATA=/var/data

WORKDIR /app
# Código do módulo PJ, versão de 21/12 (tela de escolha PF/PJ, realizado editável, histórico editável, reserva sem clique repetido).
COPY ["arkus-pj-entrega_app (3).py", "./app.py"]
COPY logo.png ./

# Dados (banco, backups, e-mails de teste) ficam em /var/data, que é o disco persistente do Render.
# O diretório é criado aqui para que o usuário 'arkus' consiga gravar mesmo sem disco montado (teste local).
RUN mkdir -p /var/data && useradd --create-home arkus && chown -R arkus /var/data
USER arkus

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/saude' % os.environ.get('PORT','8000'), timeout=4)" || exit 1

CMD ["python", "app.py"]
