# The workflow dispatcher: one Python process, stdlib only, no project
# install. Built from the repository root so the module and its schedule are
# copied from where the tests check them:
#
#   fly deploy --config deploy/dispatch/fly.toml --ha=false
FROM python:3.12-slim
WORKDIR /app
COPY pipeline/__init__.py pipeline/__init__.py
COPY pipeline/jobs/__init__.py pipeline/jobs/__init__.py
COPY pipeline/jobs/dispatch_workflows.py pipeline/jobs/dispatch_workflows.py
COPY pipeline/config/dispatch_schedule.json pipeline/config/dispatch_schedule.json
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "pipeline.jobs.dispatch_workflows", "serve"]
