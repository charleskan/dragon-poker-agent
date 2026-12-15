FROM python:3.11-slim-bookworm
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OPENBLAS_NUM_THREADS=1
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY requirements-stream.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements-stream.txt
COPY drapo/ ./drapo/
COPY model/pve.npz ./model/pve.npz
COPY model/skills.npz ./model/skills.npz
COPY tests/ ./tests/
USER 65532:65532
RUN python -m unittest discover -s tests
ENTRYPOINT ["python","-m","drapo"]
CMD ["plan","5 6 8","3 7 10 K"]
