FROM python:3.12-slim
WORKDIR /app
COPY investigation/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd -u 10001 --create-home pulse && mkdir /state && chown pulse /state
COPY investigation/*.py ./investigation/
ENV DB_PATH=/state/pulse.sqlite PYTHONDONTWRITEBYTECODE=1
USER pulse
EXPOSE 8010
CMD ["uvicorn","investigation.api:factory","--factory","--host","0.0.0.0","--port","8010","--no-access-log"]
