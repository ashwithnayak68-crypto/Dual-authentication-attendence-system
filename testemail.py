import smtplib
from email.message import EmailMessage

# Replace these with your info
GMAIL = "ashwithnayak68@gmail.com"
APP_PASSWORD = "zowpkukomeayldlv"  # ← Paste without spaces

msg = EmailMessage()
msg['Subject'] = 'Test Email'
msg['From'] = GMAIL
msg['To'] = GMAIL

msg.set_content('Hello! This is a test.')

with smtplib.SMTP('smtp.gmail.com', 587) as server:
    server.starttls()
    server.login(GMAIL, APP_PASSWORD)
    server.send_message(msg)

print("✅ Email sent!")
