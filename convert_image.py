import base64
import os

image_path = "students/ashwith.jpg"
if not os.path.exists(image_path):
    print(f"Error: The image file '{image_path}' was not found. Please ensure it is in the 'students' directory.")
else:
    with open(image_path, "rb") as image_file:
        encoded_string = base64.b64encode(image_file.read()).decode('utf-8')
        print("Copy the following string and paste it into the app.py file where prompted:")
        print("\n" + encoded_string)