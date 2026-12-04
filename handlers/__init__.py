from aiogram import Router

from .admin import router as admin_router
from .callbacks import router as callbacks_router
from .commands import router as commands_router
from .filter_fsm import router as filters_router
from .menu import router as menu_router

router = Router(name="root")
router.include_router(commands_router)
router.include_router(menu_router)
router.include_router(admin_router)
router.include_router(filters_router)
router.include_router(callbacks_router)
