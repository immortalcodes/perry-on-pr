from pydantic_settings import BaseSettings
from pydantic import Field
from typing import Dict


class GitHubConfig(BaseSettings):
    token: str = Field(..., env="GITHUB_TOKEN")
    username: str = Field(..., env="GITHUB_USERNAME")
    repos: list[str] = []  # Optional: limit search to certain repos
    pr_limit: int = 20  

    class Config:
        env_prefix = "GITHUB_"
        env_file = ".env"

class Settings:
    github = GitHubConfig()



settings = Settings()


