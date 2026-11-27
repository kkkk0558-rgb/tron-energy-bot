"""生成后台两步验证密钥：把输出的 ADMIN_WEB_TOTP_SECRET 填入 .env，并用验证器 App 添加。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.totp import new_secret, now_code, uri  # noqa: E402

s = new_secret()
print(f"ADMIN_WEB_TOTP_SECRET={s}\n")
print("在 Google Authenticator / Authy / 1Password 中「手动输入密钥」，或用以下链接生成二维码：")
print(uri(s))
print(f"\n当前验证码（用于核对）：{now_code(s)}")
