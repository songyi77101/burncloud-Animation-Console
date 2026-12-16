FROM python:3.12-alpine

# pymysql：只读查站点库（分组 / 渠道 / 账号 / API 密钥）
# bcrypt + argon2-cffi：站点账号密码只有这两种哈希格式，登录时在本站侧比对
RUN pip install --no-cache-dir pymysql==1.1.1 bcrypt==4.2.1 argon2-cffi==23.1.0

WORKDIR /app
COPY burncloud_upload_service.py /app/burncloud_upload_service.py

EXPOSE 8090
CMD ["python", "/app/burncloud_upload_service.py"]
