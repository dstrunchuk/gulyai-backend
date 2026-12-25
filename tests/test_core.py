"""Offline integration tests: actual FastAPI endpoints, in-memory DB, fake Telegram delivery."""
import os, sys, unittest, time, json, hmac, hashlib, asyncio, uuid
from datetime import datetime,timezone,timedelta
from pathlib import Path
from urllib.parse import urlencode
from types import SimpleNamespace
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
os.environ["TELEGRAM_TOKEN"]="offline-test-token"
os.environ["GULYAI_BACKGROUND"]="0"
from fastapi.testclient import TestClient
import main
import background_tasks as bg
from security import verify_init_data
from invite_sign import create_invite, verify_invite
from domain import distance
KEY=os.environ["TELEGRAM_TOKEN"]

def signed(uid,ts=None,username="tester"):
    data={"auth_date":str(int(time.time()) if ts is None else ts),"user":json.dumps({"id":uid,"first_name":"Тест","username":username},separators=(",",":"))}
    secret=hmac.new(b"WebAppData",KEY.encode(),hashlib.sha256).digest()
    data["hash"]=hmac.new(secret,"\n".join(f"{k}={v}" for k,v in sorted(data.items())).encode(),hashlib.sha256).hexdigest()
    return urlencode(data)

def hdr(uid):return {"X-Telegram-Init-Data":signed(uid)}

class Table:
    def __init__(self,rows,name):self.name=name;self.rows=rows;self.filters=[];self.op="select";self.cols="*";self.maximum=None;self.data=None
    def select(self,cols="*",count=None):self.cols=cols;return self
    def update(self,data):self.op="update";self.data=data;return self
    def insert(self,data):self.op="insert";self.data=data;return self
    def upsert(self,data,on_conflict="chat_id"):self.op="upsert";self.data=data;self.conflict=on_conflict.split(",");return self
    def in_(self,k,v):self.filters.append(lambda r:str(r.get(k)) in [str(x) for x in v]);return self
    def delete(self):self.op="delete";return self
    def eq(self,k,v):self.filters.append(lambda r: str(r.get(k))==str(v));return self
    def neq(self,k,v):self.filters.append(lambda r: str(r.get(k))!=str(v));return self
    def or_(self,condition):
        pieces=[part.split(".",2) for part in condition.split(",")]
        def any_match(row):
            for k,op,v in pieces:
                value=row.get(k)
                if op=="is" and v=="null" and value is None:return True
                if op=="eq" and str(value)==v:return True
                if value is None:continue
                if op=="gte" and str(value)>=v:return True
                if op=="lt" and str(value)<v:return True
            return False
        self.filters.append(any_match);return self
    def gt(self,k,v):self.filters.append(lambda r:r.get(k) is not None and r[k]>v);return self
    def gte(self,k,v):self.filters.append(lambda r:r.get(k) is not None and r[k]>=v);return self
    def lt(self,k,v):self.filters.append(lambda r:r.get(k) is not None and r[k]<v);return self
    def lte(self,k,v):self.filters.append(lambda r:r.get(k) is not None and r[k]<=v);return self
    @property
    def not_(self):return self
    def is_(self,k,v):self.filters.append(lambda r:r.get(k) is not None);return self
    def limit(self,n):self.maximum=n;return self
    def execute(self):
        matched=[r for r in self.rows if all(f(r) for f in self.filters)]
        count=len(matched)
        if self.maximum is not None:matched=matched[:self.maximum]
        if self.op=="insert":
            if self.name=="gulyai_reports":self.data.update(id=str(uuid.uuid4()),status="pending",created_at=datetime.now(timezone.utc).isoformat())
            self.rows.append(self.data);matched=[self.data]
        elif self.op=="upsert":
            existing=next((r for r in self.rows if all(r.get(k)==self.data.get(k) for k in self.conflict)),None)
            if existing is None:self.rows.append(self.data);matched=[self.data]
            else:existing.update(self.data);matched=[existing]
        elif self.op=="update":
            for r in matched:r.update(self.data)
        elif self.op=="delete":
            for r in matched:self.rows.remove(r)
        if self.cols!="*":matched=[{k:r.get(k) for k in self.cols.split(",")} for r in matched]
        return SimpleNamespace(data=[r.copy() for r in matched],count=count)

class DB:
    def __init__(self):self.rows={"users":[],"gulyai_metrics":[{"name":"profiles_created_min","value":281}],"gulyai_moderation":[],"gulyai_reports":[],"gulyai_blocks":[],"gulyai_plans":[],"gulyai_nearby_alerts":[]}
    def table(self,name):return Table(self.rows[name],name)

class Core(unittest.TestCase):
    def setUp(self):
        self.db=DB();self.sent=[];main.recent.clear();main._support_recent.clear()
        main.app.dependency_overrides[main.database]=lambda:self.db
        self.old_send=main.telegram_send
        async def send(uid,text,markup=None):self.sent.append((str(uid),text,markup));return {}
        main.telegram_send=send
        self.client=TestClient(main.app)
    def tearDown(self):
        main.app.dependency_overrides.clear();main.telegram_send=self.old_send
    def register(self,uid,name):
        r=self.client.post("/api/form",headers=hdr(uid),data={"name":name,"address":"Брест, Центр","age":"28","activity":"Прогулка","interests":"Тест","consent":"true"})
        self.assertEqual(r.status_code,200,r.text);return r.json()["profile"]
    def online(self,uid,lat=52.09,lon=23.69):
        r=self.client.post("/api/update-profile",headers=hdr(uid),json={"status":"online","status_duration":1,"latitude":lat,"longitude":lon})
        self.assertEqual(r.status_code,200,r.text);return r.json()["profile"]
    def test_security(self):
        self.assertEqual(verify_init_data(signed(99),KEY)["id"],99)
        with self.assertRaises(ValueError):verify_init_data(signed(99).replace("99","89"),KEY)
        with self.assertRaises(ValueError):verify_init_data(signed(99,int(time.time())-90000),KEY)
        self.assertEqual(self.client.get("/api/me").status_code,401)
        self.register(1,"Дима"); self.register(2,"Марта")
        self.assertEqual(self.client.post("/api/update-profile",headers=hdr(1),json={"chat_id":2,"activity":"Кофе"}).status_code,403)
        self.assertEqual(self.client.post("/api/delete-profile",json={"chat_id":2}).status_code,401)
        self.assertEqual(self.client.get("/api/profile/2",headers=hdr(1)).status_code,404)
    def test_full_flow(self):
        self.assertIsNone(self.client.get("/api/me",headers=hdr(1)).json()["profile"])
        self.register(1,"Дима");self.register(2,"Марта");self.register(3,"Далеко")
        self.online(1);self.online(2,52.091,23.691);self.online(3,53.9,27.56)
        people=self.client.get("/api/people?radius=500",headers=hdr(1)).json()
        self.assertEqual(len(people),1);self.assertEqual(people[0]["chat_id"],"2")
        self.assertNotIn("latitude",people[0]);self.assertNotIn("longitude",people[0]);self.assertEqual(people[0]["address"],"Брест")
        self.assertEqual(self.client.get("/api/people?radius=500&activity=Кофе",headers=hdr(1)).json(),[])
        r=self.client.post("/api/send-meet-request",headers=hdr(1),json={"to":"2","message":"Погуляем?"})
        self.assertEqual(r.status_code,200,r.text);self.assertEqual(self.sent[0][0],"2")
        packet=self.sent[0][2]["inline_keyboard"][1][0]["callback_data"].split(":",1)[1]
        self.assertEqual(verify_invite(packet,2,KEY),1)
        with self.assertRaises(ValueError):verify_invite(packet,3,KEY)
        self.assertEqual(self.client.post("/api/send-meet-request",headers=hdr(1),json={"to":"2"}).status_code,429)
        self.client.post("/api/set-offline",headers=hdr(2),json={})
        self.assertEqual(self.client.get("/api/people?radius=500",headers=hdr(1)).json(),[])
        self.assertEqual(self.client.get("/api/profile/1?invite="+packet,headers=hdr(2)).status_code,200)
        self.assertEqual(self.client.post("/api/delete-profile",headers=hdr(2),json={}).status_code,200)
        self.assertIsNone(self.client.get("/api/me",headers=hdr(2)).json()["profile"])
    def test_expiry(self):
        self.register(1,"Дима");self.online(1)
        self.db.rows["users"][0]["created_at"]=(datetime.now(timezone.utc)-timedelta(days=31)).isoformat()
        # A recent online date protects even a very old profile.
        self.assertIsNotNone(self.client.get("/api/me",headers=hdr(1)).json()["profile"])
        self.db.rows["users"][0]["last_online_date"]=(datetime.now(timezone.utc)-timedelta(days=32)).date().isoformat()
        self.assertIsNone(self.client.get("/api/me",headers=hdr(1)).json()["profile"])
        self.assertEqual(self.client.get("/api/stats",headers=hdr(1)).json(),{"count":0,"total_created_min":281})
        self.register(1,"Дима")
        self.assertEqual(len(self.db.rows["users"]),1)
        self.assertEqual(self.client.get("/api/stats",headers=hdr(1)).json()["count"],1)
    def test_long_ids_and_distance(self):
        token=create_invite(2**52-1,2**52-2,KEY)
        self.assertLessEqual(len("a:"+token),64)
        self.assertEqual(verify_invite(token,2**52-2,KEY),2**52-1)
        self.assertLess(distance(52.09,23.69,52.091,23.691),200)
        self.assertGreater(distance(52.09,23.69,53.9,27.56),300000)
    def test_notifications_and_cleanup(self):
        moment=datetime(2026,12,24,18,0,tzinfo=timezone.utc)
        def row(uid,created,last,online=False):
            return {"chat_id":str(uid),"created_at":created.isoformat(),"last_online_date":last.date().isoformat() if last else None,"age":28,"status":"online" if online else "offline","online_until":int(moment.timestamp()*1000)+3600000 if online else None,"latitude":52.09,"longitude":23.69,"photo_url":None}
        self.db.rows["users"]=[row(1,moment-timedelta(days=45),moment,True),row(2,moment-timedelta(days=40),moment-timedelta(days=1)),row(3,moment-timedelta(days=40),moment-timedelta(days=31))]
        old=bg.local_time; bg.local_time=lambda user,now:now
        try:
            asyncio.run(bg.notices(self.db,main.telegram_send,moment))
            self.assertEqual([x[0] for x in self.sent],["2"])
            asyncio.run(bg.notices(self.db,main.telegram_send,moment))
            self.assertEqual(len(self.sent),1)
            asyncio.run(bg.purge_expired(self.db,main.telegram_send,moment))
            self.assertEqual({x["chat_id"] for x in self.db.rows["users"]},{"1","2"})
            self.assertEqual(self.sent[-1][0],"3")
            self.assertEqual(self.db.rows["gulyai_metrics"][0]["value"],281)
        finally:bg.local_time=old
    def test_smart_notifications_closed_app(self):
        moment=datetime(2026,12,24,10,0,tzinfo=timezone.utc)
        end=int(moment.timestamp()*1000)+3600000
        def row(uid,online=True,lat=52.09,lon=23.69,radius=500):
            return {"chat_id":str(uid),"age":28,"created_at":moment.isoformat(),"last_online_date":moment.date().isoformat(),
                    "status":"online" if online else "offline","online_until":end if online else None,
                    "nearby_radius_m":radius,"latitude":lat,"longitude":lon}
        self.db.rows["users"]=[row(1),row(2,False)]
        old=bg.local_time;bg.local_time=lambda user,now:now
        try:
            # Nobody nearby yet. There is no running Mini App or client connection.
            asyncio.run(bg.notices(self.db,main.telegram_send,moment))
            self.assertEqual(self.sent,[])
            self.db.rows["users"][1].update(status="online",online_until=end)
            self.db.rows["users"].append(row(3,lat=52.11))
            self.db.rows["users"].append(row(4))
            self.db.rows["gulyai_blocks"]=[{"owner":"4","target":"1"}]
            self.db.rows["users"].append(row(5))
            self.db.rows["gulyai_moderation"]=[{"chat_id":"5","permanent":True}]
            asyncio.run(bg.notices(self.db,main.telegram_send,moment+timedelta(minutes=10)))
            first=[x for x in self.sent if x[0]=="1"]
            self.assertEqual(len(first),1)
            self.assertTrue(first[0][2]["inline_keyboard"][0][0]["web_app"]["url"].startswith("https://"))
            state=next(x for x in self.db.rows["gulyai_nearby_alerts"] if x["chat_id"]=="1")
            self.assertEqual(state["seen"],["2"])
            # Durable state prevents duplicates after repeated scans, including restarts.
            asyncio.run(bg.notices(self.db,main.telegram_send,moment+timedelta(minutes=20)))
            self.assertEqual(len([x for x in self.sent if x[0]=="1"]),1)
            # Another eligible nearby person appears later; receiver gets one new digest.
            self.db.rows["users"].append(row(6))
            asyncio.run(bg.notices(self.db,main.telegram_send,moment+timedelta(minutes=30)))
            self.assertEqual(len([x for x in self.sent if x[0]=="1"]),2)
            self.assertEqual(state["seen"],["2","6"])
            # Ending the session prevents further immediate alerts.
            self.db.rows["users"][0].update(status="offline",online_until=None)
            self.db.rows["users"].append(row(7))
            asyncio.run(bg.notices(self.db,main.telegram_send,moment+timedelta(minutes=40)))
            self.assertEqual(len([x for x in self.sent if x[0]=="1"]),2)
            self.db.rows["users"][0].update(status="online",online_until=end)
            asyncio.run(bg.notices(self.db,main.telegram_send,moment+timedelta(hours=1,minutes=1)))
            self.assertEqual(len([x for x in self.sent if x[0]=="1"]),2)
        finally:bg.local_time=old

    def test_notification_radius(self):
        self.register(1,"Дима");self.online(1)
        r=self.client.post("/api/update-profile",headers=hdr(1),json={"nearby_radius_m":2000})
        self.assertEqual(r.status_code,200,r.text);self.assertEqual(r.json()["profile"]["nearby_radius_m"],2000)
        self.assertEqual(self.client.get("/api/me",headers=hdr(1)).json()["profile"]["nearby_radius_m"],2000)
        self.assertEqual(self.client.post("/api/update-profile",headers=hdr(1),json={"nearby_radius_m":100000}).status_code,422)

    def test_no_cleanup_without_counter(self):
        self.db.rows["gulyai_metrics"]=[]
        self.db.rows["users"]=[{"chat_id":"3","created_at":"2025-01-01T00:00:00+00:00","last_online_date":None}]
        asyncio.run(bg.purge_expired(self.db,main.telegram_send,datetime.now(timezone.utc)))
        self.assertEqual(len(self.db.rows["users"]),1)
    def test_report_hide_and_manual_ban(self):
        self.register(1,"Дима");self.register(2,"Марта");self.online(1);self.online(2)
        report=self.client.post("/api/report",headers=hdr(1),json={"target":"2","reason":"Спам","hide":False})
        self.assertEqual(report.status_code,200,report.text)
        self.assertEqual(self.db.rows["gulyai_reports"][0]["status"],"pending")
        self.assertFalse(self.db.rows["gulyai_moderation"])
        self.assertEqual(len(self.client.get("/api/people",headers=hdr(1)).json()),1)
        self.assertEqual(self.client.post("/api/report",headers=hdr(1),json={"target":"2","reason":"Спам"}).status_code,409)
        self.client.post("/api/hide",headers=hdr(1),json={"target":"2"})
        self.assertEqual(self.client.get("/api/people",headers=hdr(1)).json(),[])
        self.assertEqual(self.client.get("/api/people",headers=hdr(2)).json(),[])
        self.client.post("/api/unhide",headers=hdr(1),json={"target":"2"})
        self.assertEqual(len(self.client.get("/api/people",headers=hdr(1)).json()),1)
        self.db.rows["gulyai_moderation"].append({"chat_id":"2","permanent":True,"warning_count":1})
        self.assertEqual(self.client.get("/api/people",headers=hdr(1)).json(),[])
        self.assertEqual(self.client.get("/api/people",headers=hdr(2)).status_code,403)
        self.assertTrue(self.client.get("/api/me",headers=hdr(2)).json()["restricted"])
    def test_plans_and_overlap(self):
        self.register(1,"Дима");self.register(2,"Марта");self.register(3,"Далеко")
        start=datetime.now(timezone.utc)+timedelta(hours=2)
        def plan(uid,point,offset):
            payload={"starts_at":(start+timedelta(minutes=offset)).isoformat(),"duration":2,"activity":"Кофе","note":"Центр","latitude":point[0],"longitude":point[1],"timezone":"Europe/Minsk"}
            response=self.client.post("/api/plans",headers=hdr(uid),json=payload)
            self.assertEqual(response.status_code,200,response.text)
            return response.json()["plan"]
        a=plan(1,(52.09,23.69),0);plan(2,(52.091,23.691),30);plan(3,(53.90,27.56),0)
        self.assertNotIn("latitude",a)
        rows=self.client.get("/api/plans/people",headers=hdr(1)).json()
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["chat_id"],"2")
        self.assertNotIn("latitude",rows[0]);self.assertEqual(rows[0]["plan"]["note"],"Центр")
        self.assertEqual(self.client.post("/api/plans/invite",headers=hdr(1),json={"to":"2"}).status_code,200)
        self.client.post("/api/plans/cancel",headers=hdr(2),json={})
        self.assertEqual(self.client.get("/api/plans/people",headers=hdr(1)).json(),[])
    def test_support_authenticated_and_throttled(self):
        self.assertEqual(self.client.post("/api/support",json={"message":"Вопрос"}).status_code,401)
        result=self.client.post("/api/support",headers=hdr(1),json={"message":"Вопрос"})
        self.assertEqual(result.status_code,200,result.text)
        self.assertIn("Запрос Gulyai\nID: 1\n",self.sent[0][1])
        self.assertEqual(self.client.post("/api/support",headers=hdr(1),json={"message":"Ещё"}).status_code,429)
    def test_no_broadcast_without_secret(self):
        os.environ.pop("BROADCAST_SECRET",None)
        self.assertEqual(self.client.post("/api/text",headers={"Authorization":"Bearer None"},json={"message":"test"}).status_code,403)
if __name__=="__main__":unittest.main(verbosity=2)
