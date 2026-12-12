"""Web 入口：FastAPI + WebSocket + 时间轴 UI。

- ``server.py`` 暴露 ASGI app；
- ``static/`` 放 HTML/CSS/JS 静态资源；
- 不放业务逻辑，只做读 + 写（确认 / 失败）转发，事务由 ``db.py`` 统一保证。
"""
