import asyncio
import os
import threading

from flask import Flask
from bot import dp, bot, set_bot_commands
from db import init_db

app = Flask(__name__)


@app.route('/')
@app.route('/health')
def health():
    return 'OK', 200


def run_bot():
    async def startup():
        await init_db()
        await set_bot_commands(bot)
        await dp.start_polling(bot, handle_signals=False)  # <-- вот это

    asyncio.run(startup())


if __name__ == '__main__':
    threading.Thread(target=run_bot, daemon=True).start()
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)