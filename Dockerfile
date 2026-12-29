# ARKUS-Finanças: imagem mínima (só biblioteca padrão do Python, sem dependências).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    ARKUS_HOST=0.0.0.0 \
    ARKUS_DATA=/var/data

WORKDIR /app
# Servidor: o app.py vem em duas partes (o conector não aceita o arquivo inteiro de uma vez); juntamos no build.
# Interface: o arquivo c31f1afdb766b5e3.html (versão da Rodada 3, SHA 2d8ee81e) é copiado como pagina.html.
COPY arkus-pj-entrega_app_r3a.py arkus-pj-entrega_app_r3b.py ./
RUN cat arkus-pj-entrega_app_r3a.py arkus-pj-entrega_app_r3b.py > app.py && rm arkus-pj-entrega_app_r3a.py arkus-pj-entrega_app_r3b.py
COPY c31f1afdb766b5e3.html ./pagina.html
COPY logo.png ./

RUN mkdir -p /var/data && useradd --create-home arkus && chown -R arkus /var/data
USER arkus

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/saude' % os.environ.get('PORT','8000'), timeout=4)" || exit 1

CMD ["python", "app.py"]
