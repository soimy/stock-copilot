FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY stock_copilot/ stock_copilot/
COPY hosted.py LICENSE ./
RUN chmod -R a+rX stock_copilot && chmod a+r hosted.py
USER 65532:65532
RUN python -B -c "import hosted"
EXPOSE 8080
CMD ["python", "-B", "hosted.py"]
