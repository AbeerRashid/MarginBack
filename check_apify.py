import os
from dotenv import load_dotenv
from apify_client import ApifyClient
load_dotenv()
token = os.getenv("APIFY_TOKEN")
if not token:
    raise SystemExit("APIFY_TOKEN is empty - check your .env file")
client = ApifyClient(token)
print("Connected as:", client.user().get()["username"])  # ask "who am I?"
