from aiogram import Router
from app.bot.books import router as books_router
from app.bot.downloads import router as downloads_router
from app.bot.search import router as search_router
router = Router()
router.include_routers(search_router, books_router, downloads_router)
