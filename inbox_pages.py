"""Routes for the Today inbox."""
from inbox import mark_seen, view
from web import json_response


def register(app):
    if app.config is None:
        return
    app.page('/', 'inbox.html', title='Today')
    app.page('/inbox', 'inbox.html')
    app.router.get('/api/inbox', lambda request: json_response(view(app)))
    app.router.post('/api/inbox/seen', lambda request: json_response(mark_seen(app, request.json())))
