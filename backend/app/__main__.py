"""Start the existing API with the application-owned local service configuration."""
from app.config import get_settings
import uvicorn

if __name__ == "__main__":
    settings = get_settings()
    uvicorn.run("app.main:app", host=settings.api_host, port=settings.api_port)
