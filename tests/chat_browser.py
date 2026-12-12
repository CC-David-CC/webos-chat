"""Test mounted Chat with disposable SQLite accounts. All browser routes stay local."""
import argparse
import sqlite3
from pathlib import Path
import sys
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from test_registered_chat import RegisteredChatTest

ORIGIN = 'http://127.0.0.1:8173/'
SHELL = """<!doctype html><meta name=viewport content="width=device-width, initial-scale=1">
<style>html,body{height:100%;margin:0}body{display:flex;flex-direction:column}</style>
<script type=module>
import { mount } from './registered.mjs';
import { createCommandRegistry } from './command-registry.mjs';
let subject, session=0, active, controller, revision=0;
const registry = createCommandRegistry({currentSubject:()=>subject,currentSession:()=>session});
window.registry = registry;
window.calls = [];
window.reviewed = [];
window.notifyChat = () => controller.enqueue(new TextEncoder().encode(String(++revision)+'\\n'));
window.fetch = async (path, opts) => {
  if (path !== '/api/chat/live' || opts.method !== 'POST') throw Error('Unexpected fetch');
  const stream = new ReadableStream({start(ctrl) {
    controller = ctrl;
    opts.signal.addEventListener('abort', () => ctrl.close(), {once:true});
  }});
  return new Response(stream, {headers:{'Content-Type':'application/x-ndjson'}});
};
window.openChat = owner => {
  active?.dispose();
  subject = owner;
  const generation = ++session;
  const valid = () => subject === owner && generation === session;
  const files = {async request(operation, fields) {
    if (!valid() || !owner || fields.resource !== 'chat') throw Error('Wrong session');
    calls.push(operation);
    if (operation === 'listen') return {ticket:'a'.repeat(43)};
    if (operation === window.failNext) {
      window.failNext = null;
      throw Error('Temporary failure');
    }
    const result = await dispatchChat(operation, fields);
    if (operation === window.delayNext) {
      window.delayNext = null;
      await new Promise(resolve => {window.release = resolve});
    }
    if (operation === window.dropReply) {
      window.dropReply = null;
      throw Error('Receipt interrupted');
    }
    if (result.failure) throw Error(result.failure);
    return result;
  }};
  const commands = subject ? registry.scope({windowId:'chat',appId:'webos-chat',owner,isOpen:valid}) : null;
  const storage = {signedInSubject:()=>subject,accountFileContext:async()=>({files,valid,owner})};
  active = mount({document, storage, commands});
  document.body.replaceChildren(active.element);
};
window.dismissChat = () => {active.dispose(); document.body.replaceChildren()};
window.changeUser = () => {subject='other';session++};
window.summary = (args={}) => registry.execute({windowId:'chat',command:'get-chat-summary',args});
</script>"""


def start(page, data, registry):
    def intercept(route):
        url = route.request.url
        if url == ORIGIN:
            return route.fulfill(body=SHELL, content_type='text/html')
        if url == ORIGIN + 'command-registry.mjs':
            return route.fulfill(path=registry, content_type='text/javascript')
        for name in ('registered.mjs', 'transport.mjs', 'registered.css', 'style.css'):
            if url == ORIGIN + name:
                kind = 'text/css' if name.endswith('css') else 'text/javascript'
                return route.fulfill(path=ROOT / name, content_type=kind)
        route.abort()

    def dispatch(operation, fields):
        assert fields.pop('resource') == 'chat'
        try:
            return data.request(data.alex, operation, **fields)
        except ValueError as error:
            return {'failure': str(error)}

    page.expose_function('dispatchChat', dispatch)
    page.route('**/*', intercept)
    page.goto(ORIGIN)
    page.wait_for_function('typeof openChat === "function"')


def demo(browser, width, args):
    data = RegisteredChatTest()
    data.setUp()
    page = browser.new_page(viewport={'width': width, 'height': 810 if width > 600 else 740},
                            has_touch=width < 600, is_mobile=width < 600, service_workers='block')
    page.set_default_timeout(5000)
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    page.on('requestfailed', lambda req: errors.append(req.failure))
    try:
        start(page, data, args.registry.resolve())
        renderer = page.evaluate("""() => {
          const gl = document.createElement("canvas").getContext("webgl2");
          return gl.getParameter(gl.getExtension("WEBGL_debug_renderer_info").UNMASKED_RENDERER_WEBGL);
        }""")
        print(width, renderer, flush=True)
        assert renderer and ('SwiftShader' in renderer) == (args.renderer == 'software')
        exercise(page, data, args, width)
        assert not errors, errors
        print('PASS', width, flush=True)
    except Exception:
        if args.capture:
            page.screenshot(path=args.capture / f'problem-{args.renderer}-{width}.png')
        raise
    finally:
        page.close()
        data.doCleanups()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--registry', type=Path, required=True)
    parser.add_argument('--renderer', choices=('gpu','software'), default='software')
    parser.add_argument('--width', type=int, nargs='+', default=[390,1366])
    parser.add_argument('--capture', type=Path)
    args = parser.parse_args()
    if args.capture:
        args.capture.mkdir(parents=True, exist_ok=True)
    flags = (['--enable-gpu', '--use-gl=angle', '--use-angle=gl'] if args.renderer == 'gpu'
             else ['--use-gl=angle', '--use-angle=swiftshader', '--enable-unsafe-swiftshader'])
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chromium', args=flags)
        try:
            for width in args.width:
                demo(browser, width, args)
        finally:
            browser.close()

def exercise(page, data, args, width):
    ev, at = page.evaluate, page.locator
    owner = data.alex.sub

    def click(locator):
        if width < 600:
            locator.tap()
        else:
            locator.click()

    def shot(name):
        if args.capture:
            page.screenshot(path=args.capture / f'{name}-{args.renderer}-{width}.png')

    def member():
        ev('sub=>openChat(sub)',owner)
        expect(at('#identity')).to_contain_text('alex')

    def request(target, op, **payload):
        return data.request(target, op, **payload)

    def review(container, action, accepted):
        before = ev('calls.filter(c=>c.startsWith("friend-")).length')
        seen = []
        def respond(dialog):
            seen.append(dialog.message)
            dialog.accept() if accepted else dialog.dismiss()
        page.once('dialog', respond)
        click(at(container).get_by_role('button',name=action,exact=True).first)
        assert len(seen) == 1 and ('casey' in seen[0] or 'jordan' in seen[0]), seen
        assert ev('calls.filter(c=>c.startsWith("friend-")).length') == before + int(accepted)

    ev('openChat(null)')
    expect(at('.registered')).to_contain_text('Sign in to use Chat')
    assert ev('calls.length === 0 && registry.list().length === 0')
    ev('window.failNext="snapshot"')
    ev('sub=>openChat(sub)', owner)
    expect(at('#failure')).to_have_text('Temporary failure')
    expect(at('#retry')).to_be_focused()
    shot('retry')
    click(at('#retry'))
    q = at('#query')
    expect(q).to_be_focused()
    expect(at('#friends')).to_contain_text('Add friend')
    assert ev('summary()') == {'friends':0,'incoming':0,'outgoing':0,'conversations':0,'unread':0}
    assert ev("summary({subject:'other'}).then(()=>false, e=>e instanceof TypeError)")
    shot('first')
    click(at('#identity'))
    nickname = at('#display-name')
    expect(nickname).to_be_focused()
    nickname.fill('Uncommitted')
    nickname.press('Escape')
    expect(at('#identity')).to_be_focused()
    click(at('#identity'))
    expect(nickname).to_have_value('')
    nickname.fill('A'*64)
    nickname.press('Enter')
    expect(at('#identity')).to_contain_text('A'*64)
    assert at('.top').evaluate('el=>el.scrollWidth<=el.clientWidth')
    click(at('#identity'))
    expect(nickname).to_be_in_viewport(ratio=1)
    nickname.fill('Alex Example')
    click(at('#profile-form').get_by_role('button',name='Save'))
    expect(at('#identity')).to_contain_text('Alex Example')
    q.fill('  ')
    q.press('Enter')
    expect(at('#notice')).to_contain_text('Enter a username')
    ev('window.failNext="search"')
    q.fill('casey')
    q.press('Enter')
    expect(at('#notice')).to_contain_text('Temporary failure')
    expect(at('#results-panel')).to_be_hidden()
    expect(q).to_have_value('casey')
    q.fill('nomatch')
    q.press('Enter')
    expect(at('#results')).to_contain_text('No matching')
    click(at('#clear-results'))
    expect(q).to_be_focused()
    ev('window.delayNext="search"')
    q.fill('casey')
    q.press('Enter')
    page.wait_for_function('typeof release === "function"')
    q.fill('jordan')
    ev('release()')
    expect(at('#results-panel')).to_be_hidden()
    q.press('Enter')
    expect(at('#results')).to_contain_text('jordan')
    expect(at('#results')).not_to_contain_text('casey')
    review('#results', 'Add friend', False)
    review('#results', 'Add friend', True)
    expect(at('#requests')).to_contain_text('Request sent')
    expect(at('#summary')).to_contain_text('Sent requests 1')
    assert ev('summary()')['outgoing'] == 1
    review('#requests', 'Cancel request', True)
    expect(at('#requests')).to_contain_text('No pending')
    click(at('#clear-results'))
    request(data.casey,'friend-request',peer=owner)
    ev('notifyChat()')
    expect(at('#requests')).to_contain_text('casey')
    expect(at('#summary')).to_contain_text('Incoming 1')
    assert ev('summary()')['incoming'] == 1
    review('#requests', 'Accept', True)
    expect(at('#friends')).to_contain_text('casey')
    click(at('#friends').get_by_role('button',name='Message',exact=True))
    message = at('#message')
    expect(message).to_be_enabled()
    expect(at('#history')).to_contain_text('No messages')
    chat = request(data.alex, 'snapshot')['conversations'][0]['id']
    message.fill('  ')
    message.press('Enter')
    expect(at('#notice')).to_contain_text('Type a message')
    ev('window.dropReply="send"')
    message.fill('Once only')
    message.press('Enter')
    expect(at('#notice')).to_contain_text('Receipt interrupted')
    expect(at('#notice')).to_contain_text('retry this draft')
    expect(message).to_have_value('Once only')
    click(at('#compose button'))
    expect(message).to_have_value('')
    expect(at('#history .message')).to_have_count(1)
    assert len(request(data.casey, 'messages', conversation=chat, after=0, before=0)['messages']) == 1
    request(data.alex,'friend-request',peer=data.jordan.sub)
    request(data.jordan,'friend-accept',peer=owner)
    request(data.alex,'direct',peer=data.jordan.sub)
    ev('notifyChat()')
    expect(at('#threads button')).to_have_count(2)
    ev('window.delayNext="send"; delete window.release')
    message.fill('First message')
    message.press('Enter')
    page.wait_for_function('typeof release === "function"')
    message.fill('Next draft')
    if width <= 560:
        click(at('#back'))
    click(at('#threads button').filter(has_text='jordan'))
    expect(message).to_have_value('')
    expect(at('#compose button')).to_be_enabled()
    ev('release()')
    expect(at('#threads button').filter(has_text='casey')).to_contain_text('Draft')
    if width <= 560:
        click(at('#back'))
    click(at('#threads button').filter(has_text='casey'))
    expect(message).to_have_value('Next draft')
    expect(at('#history')).to_contain_text('First message')
    assert at('.registered').evaluate('e=>e.scrollWidth<=e.clientWidth')
    shot('draft')
    click(at('#identity'))
    nickname.fill('Alex New')
    nickname.press('Enter')
    expect(at('#history .message strong').first).to_have_text('Alex New')
    expect(message).to_have_value('Next draft')
    ev('dismissChat()')
    assert ev('registry.list().length === 0')
    for n in range(54):
        data.send(chat, body='Earlier '+str(n))
    member()
    expect(at('#identity')).to_contain_text('Alex New')
    click(at('#threads button').filter(has_text='casey'))
    expect(message).to_have_value('')
    expect(at('#history .message')).to_have_count(50)
    click(at('#older'))
    expect(at('#history .message')).to_have_count(56)
    expect(at('#history')).to_contain_text('Once only')
    if width <= 560:
        click(at('#back'))
    else:
        click(at('#people'))
    request(data.casey,'send',conversation=chat,clientId='2a07b0e9-7a83-4039-ae9c-3fd24d42eb95',body='New message')
    ev('notifyChat()')
    expect(at('#summary')).to_contain_text('Unread 1')
    assert ev('summary()') == {'friends':2,'incoming':0,'outgoing':0,'conversations':2,'unread':1}
    assert ev('summary()')['unread'] == 1
    shot('directory')
    review('#friends', 'Remove friend', False)
    review('#friends', 'Remove friend', True)
    expect(at('#friends')).not_to_contain_text('casey')
    click(at('#threads button').filter(has_text='casey'))
    expect(message).to_be_disabled()
    expect(at('#history')).to_contain_text('New message')
    data.chat.retire_account(data.casey.sub)
    with sqlite3.connect(data.accounts_db) as db:
        db.execute('DELETE FROM accounts WHERE subject=?', (data.casey.sub,))
    ev('notifyChat()')
    expect(at('#members')).to_have_text('Archived conversation')
    expect(at('#conversation-title')).to_have_text('Former member')
    expect(message).to_be_disabled()
    expect(at('#history')).not_to_contain_text('casey')
    shot('archive')
    ev('changeUser()')
    assert ev('registry.list().length === 0 && summary().then(()=>false,()=>true)')


if __name__ == '__main__':
    main()
