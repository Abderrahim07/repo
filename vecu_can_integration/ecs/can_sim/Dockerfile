# Conteneur de simulation CAN avec le firmware réel (mode "firmware").
# Construit par build_lambdas.sh (contexte = dossier build/ecs) puis poussé dans ECR.
FROM public.ecr.aws/docker/library/python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir boto3==1.35.36 openpyxl==3.1.5 numpy opencv-python-headless
# restbus + scripts (visualize_communication, dbc_to_excel, excel_to_kmatrix) + code Lambda partagé
COPY app/ /app/
ENV PYTHONUNBUFFERED=1 PYTHONPATH=/app
ENTRYPOINT ["python", "/app/entrypoint.py"]
