"""
FastAPI application: routes, error handling, and static file serving.

Run with:  uvicorn app.main:app --reload
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import db


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup: create tables and reset the empty-room timers.
    db.init_db()
    yield


app = FastAPI(title="Chatroom", lifespan=lifespan)
