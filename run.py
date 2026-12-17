import asyncio
import os
import threading

from flask import Flask
from bot import dp, bot  # импортируем готовые объекты из bot.py

app = Flask(__name__)


@app.route('/')
@app.route('/health')
def health():
    return 'OK', 200


def run_bot():
    """Запускает polling в отдельном потоке со своим event loop."""
    asyncio.run(dp.start_polling(bot))


if __name__ == '__main__':
    # 1. Бот — в фоновом потоке
    threading.Thread(target=run_bot, daemon=True).start()

    # 2. Flask — в главном потоке, слушает $PORT
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)