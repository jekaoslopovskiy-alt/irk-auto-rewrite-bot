from src.bot.handlers.community_chat import community_admin_router, community_chat_router
from src.bot.handlers.community_listener import router as community_listener_router
from src.bot.handlers.editorial import router as editorial_router
from src.bot.handlers.ugc import router as ugc_router

__all__ = [
    "community_admin_router",
    "community_chat_router",
    "community_listener_router",
    "editorial_router",
    "ugc_router",
]
