# Usar a imagem oficial do Python slim para menor tamanho
FROM python:3.12-slim

# Definir variáveis de ambiente
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PORT=8000

# Definir o diretório de trabalho no container
WORKDIR /app

# Copiar requirements e instalar dependências do Python (usando wheels binários sem build-essential na imagem final)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Criar usuário sem privilégios de root
RUN addgroup --system appuser && adduser --system --ingroup appuser --no-create-home appuser

# Copiar os arquivos do projeto com permissão do usuário não-root
COPY --chown=appuser:appuser . .

# Executar o container como usuário não-root
USER appuser

# Expor a porta que a aplicação roda
EXPOSE 8000

# Comando para rodar a aplicação usando Uvicorn
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT}"]
