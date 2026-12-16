import os,sys,tempfile,threading,socket,time
from pathlib import Path
from playwright.sync_api import sync_playwright
root=Path(__file__).resolve().parents[1]; temp=tempfile.TemporaryDirectory()
os.environ.update(PORTAL_DB_PATH=temp.name+'/test.db',DATABASE_URL='',PORTAL_ADMIN_PASSWORD='LocalBrowserTest!')
sys.path.insert(0,str(root))
from app import main as m
import uvicorn
with m.SessionLocal() as db:
 for i in range(60):
  p=m.Project(name='Browser Project '+str(i),code='BP'+str(i));db.add(p);db.flush();sub=m.SubProject(project_id=p.id,name='Main');db.add(sub);db.flush()
  if i==0:
   for j in range(250):db.add(m.ProvisionJob(project_id=p.id,sub_project_id=sub.id,profile_name='Profile '+str(j),analyst_name='A',country_code='US',device_type='desktop',os_type='windows',payload_json='{}',status='pending'))
 db.commit()
sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
server=uvicorn.Server(uvicorn.Config(m.app,host='127.0.0.1',port=port,log_level='error'))
thread=threading.Thread(target=server.run,daemon=True);thread.start()
while not server.started:time.sleep(.05)
try:
 with sync_playwright() as p:
  browser=p.chromium.launch(headless=True,args=['--no-sandbox']);page=browser.new_page();errors=[];requests=[]
  page.on('pageerror',lambda e:errors.append(str(e)));page.on('request',lambda r:requests.append(r.url))
  page.goto(f'http://127.0.0.1:{port}/login');page.fill('input[name=username]','admin');page.fill('input[name=password]','LocalBrowserTest!');page.click('button[type=submit]')
  page.locator('#projectsList .project-item').first.wait_for();assert page.locator('#projectsList .project-item').count()==60
  requests.clear();page.get_by_text('Browser Project 0',exact=True).click();page.wait_for_function("document.querySelector('#workspace').style.display === 'block'");page.wait_for_function("document.querySelector('#jobPagination').textContent.includes('250')")
  assert page.locator('#jobsTable tr').count()==100
  assert not any('/api/project-tree' in r for r in requests)
  assert not any('/review' in r for r in requests)
  page.click('#jobsNext');page.wait_for_function("document.querySelector('#jobPagination').textContent.includes('101')")
  page.get_by_text('Browser Project 1',exact=True).click();page.wait_for_function("document.querySelector('#projectHeader').textContent === 'Browser Project 1'")
  assert not errors,errors
  print('PASS real Chromium: login, 60-project sidebar, project switching, 250-job scope, 100-row pagination; no sidebar reload or automatic review on click; no page errors.')
  browser.close()
finally:server.should_exit=True;thread.join(3)
