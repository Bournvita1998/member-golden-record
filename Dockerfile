# Official Python image, from the AWS mirror to avoid Docker Hub pull limits
FROM public.ecr.aws/docker/library/python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app app
COPY data/measure_cutoffs.csv data/
USER nobody
ENV PYTHONUNBUFFERED=1
# Access logs are off because URLs contain member IDs. The app logs route templates instead.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
