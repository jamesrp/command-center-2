"""Routes for one project's page, state and local journal commands."""
import html
from collections import Counter
from center import Center, Rejected, damage_if_unreadable
from config import safe_url
from scenario import digest
from store import StoreError
from web import HttpError, file_response, html_response, json_response


@damage_if_unreadable
def project_id(state):
    return state['project']['id']


def register(app):
    single = app.config is None

    def configured(request):
        if single:
            return next(iter(app.projects.values()))
        return app.require_project(request.one('project'))

    def center(project):
        return opened(project)[0]

    def opened(project):
        """The project, and what could not be read from its sources. One read serves the whole request."""
        observations, problems = app.stored_observations(project['id'])
        try:
            selected = Center(project['journal_dir'], create=False, observations=observations)
            matches = project_id(selected.state()) == project['id']
        except (ValueError, OSError, KeyError) as error:
            raise HttpError(503, 'Configured project state unavailable; no state was created. ' + str(error),
                            code=getattr(error, 'code', 'PROJECT_UNAVAILABLE')) from error
        if not matches:
            raise HttpError(409, 'Configured journal does not match this project')
        return selected, problems

    def is_you(name):
        return app.is_actor(name)

    def decorate(state, project, problems, reported):
        """Add what only the app knows: who the person is, which links are safe and what is allowed here."""
        if not single:
            state.update(local_operations=project['local_operations'], inbox_context=True)
        if state.get('legacy'):
            return state
        if not single:
            state['reported_stacks'] = reported.other_stacks({s['id'] for s in state['stacks']})
        for stack in state['stacks']:
            for gate in stack['gates']:
                gate['yours'] = is_you(gate['active_reviewer']['reviewer_id'])
        for head in state['planning_view']['heads_up']:
            head['yours'] = is_you(head['holder'])
        for dependency in state['planning_view']['dependency_views']:
            dependency['yours'] = is_you(dependency.get('holder'))
        order = state['merge_order']
        order.update(reads=reads(order, problems, project['id']))
        for item in order['items'] + order['finished']:
            item.update(yours=is_you(item['owner']), your_step=any(is_you(p) for p in item.get('people', ())),
                        href=safe_url(item['url'], app.config.hosts) if app.config else None)
        for row in order['uncovered']:
            row.update(yours=is_you(row['author']), href=safe_url(row['url'], app.config.hosts) if app.config else None)
        for owner in order['owners']:
            owner['yours'] = is_you(owner['owner'])
        # Changes when a source reports something new, which the journal's version does not show.
        rows = [{k: v for k, v in i.items() if k != 'observed_at'} for i in order['items'] + order['finished']]
        state['reported'] = digest([rows, order['uncovered'], state.get('reported_stacks'), [(r['name'], r['error'], r['read_at'] is None) for r in order['reads']]])
        return state

    def reads(order, problems, project):
        """Each source of pull requests here: how many items it fills, when it was last read, and what went wrong since."""
        used = Counter(i['source'] for i in order['items'] + order['finished'] if i['source'])
        used.update({row['source']: 0 for row in order['uncovered']})  # Named, although it fills no item.
        try:
            known = {} if any(p['provider'] == 'store' for p in problems) else app.store.refreshes()
        except StoreError as error:
            known, problems = {}, [*problems, dict(provider='store', message=str(error))]
        for name, source in app.sources.sources.items() if app.sources else ():
            if project in getattr(source, 'projects', ()) and not known.get(name, {}).get('last_success_at'):
                used.setdefault(name, 0)  # Until its first read, only what is recorded here can be shown.
        return [dict(name=name, items=count, read_at=known.get(name, {}).get('last_success_at'), error=known.get(name, {}).get('error'))
                for name, count in used.items()] + [dict(name=p['provider'], items=0, read_at=None, error=p['message']) for p in problems]

    def view(selected, stack, status=404):
        try:
            return selected.view(stack)
        except Rejected as error:
            raise HttpError(status, str(error), code='UNKNOWN_STACK') from error

    def page(request):
        app.require_project(request.params['project'])
        return file_response('project.html')

    def state(request):
        project = configured(request)
        selected, problems = opened(project)
        return json_response(decorate(view(selected, request.one('stack')), project, problems, selected.reported))

    def history(request):
        """A page of journal records, newest first. Project state leaves them out because they only grow."""
        try:
            before = None if request.one('before') is None else int(request.one('before'))
            limit = int(request.one('limit') or 100)
        except ValueError:
            raise HttpError(400, 'before and limit must be whole numbers') from None
        if not 1 <= limit <= 500 or before is not None and before < 1:
            raise HttpError(400, 'before must be positive and limit from 1 to 500')
        return json_response(center(configured(request)).history(before, limit))

    def reference(request):
        ref = center(configured(request)).view().get('references', {}).get(request.params['id'])
        if not ref:
            raise HttpError(404, 'Unknown reference')
        return html_response(
            "<!doctype html><html lang='en'><meta charset='utf-8'><title>Synthetic tool reference</title><main><h1>"
            + html.escape(ref['title']) + '</h1><p>' + html.escape(ref['tool']) + '</p><p>' + html.escape(ref['note'])
            + "</p><p>This record models a link to coworkers' tools, not a replacement review or communication system.</p>"
            "<a href='/'>Return to dashboard</a></main></html>")

    def action(request):
        project = configured(request)
        selected, problems = opened(project)
        if not single and not project['local_operations']:
            raise HttpError(403, 'Configured project is read-only; local operations are not enabled')
        body = request.json()
        if not isinstance(body.get('action'), str) or not isinstance(body.get('payload', {}), dict):
            raise HttpError(400, 'Invalid request: Expected an action string and a payload object')
        stack = body.get('payload', {}).get('stack')
        view(selected, stack, 409)  # An unknown stack has no state to send back with a refusal.
        try:
            result = selected.command(body['action'], body.get('payload', {}), body.get('expected_version'))
        except Rejected as error:
            raise HttpError(409, str(error), state=decorate(selected.view(stack), project, problems, selected.reported)) from error
        except (ValueError, TypeError, KeyError) as error:
            raise HttpError(400, 'Invalid request: ' + str(error)) from error
        return json_response(dict(state=decorate(result, project, problems, selected.reported)))

    if single:
        app.page('/', 'project.html', title='Project')
    else:
        app.router.get('/project/{project}', page)
    app.router.get('/api/state', state)
    app.router.get('/api/history', history)
    app.router.get('/reference/{id}', reference)
    app.router.post('/api/action', action)
