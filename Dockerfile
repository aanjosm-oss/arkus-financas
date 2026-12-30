# ARKUS-Finanças: imagem mínima (só biblioteca padrão do Python, sem dependências).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    ARKUS_HOST=0.0.0.0 \
    ARKUS_DATA=/var/data

WORKDIR /app
# Servidor: o app.py vem em três partes (o conector não aceita o arquivo inteiro de uma vez); juntamos no build.
# Open Finance: belvo_motor.py é o módulo de conexão com a Belvo (lê os Secret Files em /etc/secrets).
# Interface: pagina.html é copiado como pagina.html.
COPY app_p1.py app_p2.py app_p3.py ./
RUN cat app_p1.py app_p2.py app_p3.py > app.py && rm app_p1.py app_p2.py app_p3.py
COPY 6a4a3e84f20fc2d6.py ./belvo_motor.py
COPY pagina.html ./pagina.html
COPY logo.png ./

RUN mkdir -p /var/data && useradd --create-home arkus && chown -R arkus /var/data
USER arkus

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/saude' % os.environ.get('PORT','8000'), timeout=4)" || exit 1

CMD ["python", "app.py"]
