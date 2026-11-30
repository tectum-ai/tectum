# The setup tool image: ./tectum init and ./tectum config, on a host without Python 3.11
# and ruamel.yaml. The code is not copied in: ./tectum mounts the checkout and runs it
# from there, so this image changes only when this file does.
FROM python:3.13-slim
RUN pip install --no-cache-dir --root-user-action=ignore "ruamel.yaml>=0.18,<0.19"
ENV PYTHONDONTWRITEBYTECODE=1
