import pathlib, sys, unittest
sys.path.insert(0,str(pathlib.Path(__file__).parents[1]/'controller'))
from policy import LeaseClock, available, is_pending, count_to_create, cleanup_reason

class PolicyTests(unittest.TestCase):
    def test_scale_zero(self): self.assertEqual(count_to_create(0,0,0,3),0)
    def test_burst_cap(self): self.assertEqual(count_to_create(20,0,0,3),3)
    def test_provisioning_counts(self): self.assertEqual(count_to_create(3,2,2,3),1)
    def test_busy_cap(self): self.assertEqual(count_to_create(5,0,3,3),0)
    def test_queue(self):
        self.assertTrue(is_pending({'requestId':1}))
        self.assertFalse(is_pending({'result':'succeeded'}))
        self.assertFalse(is_pending({'receiveTime':'now'}))
        self.assertFalse(is_pending({'finishTime':'now'}))
    def test_busy_not_deleted(self): self.assertIsNone(cleanup_reason(500,{'assignedRequest':{'requestId':1}},300,4500,0))
    def test_finished_offline(self): self.assertEqual(cleanup_reason(90,{'lastCompletedRequest':{'requestId':1},'status':'offline'},300,4500,0),'completed')
    def test_finished_online_wait(self): self.assertIsNone(cleanup_reason(90,{'lastCompletedRequest':{'requestId':1},'status':'online'},300,4500,0))
    def test_failed_boot(self): self.assertEqual(cleanup_reason(301,None,300,4500,1),'idle-or-bootstrap-timeout')
    def test_hard_cutoff(self): self.assertEqual(cleanup_reason(4500,{'assignedRequest':{'requestId':1}},300,4500,1),'hard-lifetime')
    def test_available(self):
        online={'id':1,'status':'online'}
        self.assertTrue(available(online,False,600))
        self.assertFalse(available(None,False,10))
        self.assertFalse(available(online,True,600))
        self.assertFalse(available({**online,'assignedRequest':{'requestId':1}},False,600))
        self.assertFalse(available({**online,'lastCompletedRequest':{'requestId':1}},False,600))
    def test_offline_agent_is_available_only_while_starting(self):
        offline={'id':1,'status':'offline'}
        self.assertTrue(available(offline,False,30))
        self.assertFalse(available(offline,False,90))

class LeaseClockTests(unittest.TestCase):
    def setUp(self):
        self.t=0
        self.clock=LeaseClock(0,60,15,now=lambda:self.t)
    def test_stalled_renewal_fails_closed_before_expiry(self):
        self.t=44; self.clock.guard()
        self.t=45
        with self.assertRaises(RuntimeError): self.clock.guard()
    def test_renewal_extends_from_request_start(self):
        self.clock.renewed(30); self.t=74; self.clock.guard()
        self.t=75
        with self.assertRaises(RuntimeError): self.clock.guard()
    def test_late_renewal_cannot_undo_a_failed_guard(self):
        self.t=45
        with self.assertRaises(RuntimeError): self.clock.guard()
        self.clock.renewed(44)
        with self.assertRaises(RuntimeError): self.clock.guard()
    def test_lost_lease_never_recovers(self):
        self.clock.lose(); self.clock.renewed(1)
        with self.assertRaises(RuntimeError): self.clock.guard()
if __name__=='__main__': unittest.main()
