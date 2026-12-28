# ARKUS-Finanças: imagem mínima (só biblioteca padrão do Python, sem dependências).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    ARKUS_HOST=0.0.0.0 \
    ARKUS_DATA=/var/data

WORKDIR /app
# Servidor (app.py), interface (pagina.html) e logo.png: a interface é lida do arquivo ao lado do app.
COPY ["arkus-pj-entrega_app (5).py", "./app.py"]
COPY pagina.html logo.png ./

RUN mkdir -p /var/data && useradd --create-home arkus && chown -R arkus /var/data
USER arkus

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/saude' % os.environ.get('PORT','8000'), timeout=4)" || exit 1

CMD ["python", "app.py"]
