from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from routers.ally_router import router

app = FastAPI(title='ALLY Web Accessibility Coach API')

app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],
    allow_credentials=False,
    allow_methods=['*'],
    allow_headers=['*'],
)

app.include_router(router)
