FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY bot.py raid.py lostark.py runtime.py cloud.py ./
RUN python cloud.py --check
CMD ["python", "cloud.py"]
