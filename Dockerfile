# ARKUS-Finanças: imagem mínima (só biblioteca padrão do Python, sem dependências).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    ARKUS_HOST=0.0.0.0 \
    ARKUS_DATA=/var/data

WORKDIR /app
# Os arquivos estão com os nomes dos links (é como foram baixados); o build os renomeia.
# Servidor: duas partes, juntadas em app.py.
COPY 6d74571f64049139.py 7205c341c2cb6728.py ./
RUN cat 6d74571f64049139.py 7205c341c2cb6728.py > app.py && rm 6d74571f64049139.py 7205c341c2cb6728.py
# Open Finance: módulo de conexão com a Belvo.
COPY 6a4a3e84f20fc2d6.py ./belvo_motor.py
# Interface.
COPY 733808a1dda0e5a6.html ./pagina.html
COPY logo.png ./

RUN mkdir -p /var/data && useradd --create-home arkus && chown -R arkus /var/data
USER arkus

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request,os; urllib.request.urlopen('http://127.0.0.1:%s/saude' % os.environ.get('PORT','8000'), timeout=4)" || exit 1

CMD ["python", "app.py"]
