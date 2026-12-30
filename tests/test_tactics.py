from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch
from drapo.vision import Board
from drapo.tactics import Situation, choose, shuffle_targets, redraw_estimate, sp_plan
from drapo.policy import decide
from drapo.skills import SkillReader, SLOTS, SEATS
import numpy as np

class TacticalTests(TestCase):
    def plan(self, field, hand, **facts):
        return choose(Board(field,hand,989,.93),'mixed',Situation(**facts))

    def test_skilled_run(self):
        facts=dict(skills=('none','attack','none','unknown'),sp_ready=True)
        pick,why,force=self.plan((7,8,9),(6,10,7,12),**facts)
        self.assertEqual((pick['rank'],why,force),('10','skill',True))
        pick,why,force=self.plan((7,8,9),(6,3,9,12),**facts)
        self.assertEqual((pick['rank'],force),('6',False))

    def test_mini(self):
        pick,why,force=self.plan((3,4,5),(3,5,11,7),protected=(4,))
        self.assertEqual((pick['rank'],why,force),('7','protect_skill',False))
        pick,_,_=self.plan((3,4,5),(3,5,6,7),protected=(4,))
        self.assertEqual(pick['rank'],'6')
        f,h=(9,10,11),(5,2,10,9)
        self.assertEqual(self.plan(f,h)[0],decide(f,h)[0])
        self.assertNotIn(self.plan(f,h,low_hp=True)[0]['rank'],('10','9'))
        with self.assertRaises(ValueError):
            self.plan(f,h,protected=(4,))

    def test_blocked(self):
        f,h=(7,8,9),(6,10,7,12)
        attack=('none','attack','none','none')
        for facts in (dict(skills=attack),dict(skills=attack,sp_used=True,sp_ready=True),
                      dict(sp_ready=True),dict(sp_ready=True,skills=('none',)*4)):
            self.assertFalse(self.plan(f,h,**facts)[-1])
        b=Board(f,h,989,.90,(1,))
        chosen,why,force=choose(b,'mixed',Situation(skills=attack,sp_ready=True))
        self.assertEqual((chosen['slot'],why,force),(1,'guided',False))

    def test_no_sp_on_missed_role_or_duplicate(self):
        facts=dict(skills=('attack',)*4,sp_ready=True)
        for hand in ((1,2,3,4),(6,7,8,9)):
            self.assertFalse(self.plan((6,7,8,9),hand,**facts)[2])

    def test_lead(self):
        h=(12,4,1,10)
        facts=dict(skills=('none','none','attack','none'),sp_ready=True)
        self.assertFalse(self.plan((),h,**facts)[2])
        c,_,force=self.plan((),h,cpu_only=True,**facts)
        self.assertEqual((c['rank'],force),('A',True))

    def test_cpu_link_and_sp_exclusion(self):
        b=Board((7,),(1,6,4,10),989,.90)
        facts=dict(skills=('none','attack','none','none'),sp_ready=True)
        cpu=Situation(**facts,cpu_only=True)
        self.assertTrue(choose(b,'mixed',cpu)[2])
        self.assertFalse(choose(b,'mixed',Situation(**facts))[2])
        self.assertEqual(sp_plan(b,cpu,True),'absolute')
        self.assertIsNone(sp_plan(b,Situation(**facts),True))
        self.assertIsNone(sp_plan(b,Situation(**facts,cpu_only=True,sp_used=True),True))
        miss=Board((7,8,9),(7,3,2,12),989,.90)
        self.assertIsNone(sp_plan(miss,cpu,False))
        self.assertEqual(sp_plan(miss,cpu,False,allow_shuffle=True),'shuffle3')
        self.assertEqual(sp_plan(miss,cpu,True,allow_shuffle=True),'absolute')

    def test_draw_three_misses_only(self):
        before=Board((7,8,9),(7,3,2,12),989,.90)
        targets=shuffle_targets(before,Situation(sp_ready=True))
        self.assertEqual(targets,(6,10))
        self.assertAlmostEqual(redraw_estimate(targets),1-35/84)
        self.assertEqual(shuffle_targets(before,Situation()),())
        self.assertEqual(shuffle_targets(before,Situation(sp_ready=True,sp_used=True)),())
        for field,hand in [((7,8,9),(7,3,2,10)),((6,7,8,9),(7,3,2,12)),
                           ((7,8,9,9),(6,3,2,12)),((7,8),(7,3,2,12))]:
            self.assertEqual(shuffle_targets(Board(field,hand,989,.88),Situation(sp_ready=True)),())
        self.assertEqual(shuffle_targets(before,Situation(sp_ready=True,protected=(7,))),())

    def test_compatible(self):
        for kind,condition in (('heal','low_hp'),('fusion','fusion_target')):
            for active in (True,False):
                c,_,force=self.plan((7,8,9),(6,10,7,12),sp_ready=True,
                                    skills=('none',kind,'none','none'),**{condition:active})
                self.assertEqual((c['rank'],force),('10' if active else '6',active))


class SkillVision(TestCase):
    def setUp(self):
        self.reader=SkillReader()
        self.b=Board((7,8,9),(6,10,7,12),989,.93)
        self.image=np.zeros((1200,540,3),np.uint8)
        def place(t,x,y):
            h,w=t.shape
            y0,x0=y-h//2,x-w//2
            self.image[y0:y0+h,x0:x0+w]=t[:,:,None]
        place(self.reader.badges[0],SLOTS[1],858)
        for x in SEATS:place(self.reader.cpu,x,764)
        place(self.reader.sp,468,46)
        self.image[60:66,414:476]=(31,212,247)
        self.image[41:55,398:410]=(25,38,142)
        place(self.reader.timer,237,727)
        self.image[722:734,257:292]=(38,199,111)

    def test_stable_hud(self):
        image=self.image
        s=self.reader.stable(image,self.b,image,self.b)
        self.assertTrue(s.sp_ready and s.cpu_only)
        self.assertEqual(s.skills,('unknown','attack','unknown','unknown'))
        self.assertTrue(choose(self.b,'mixed',s)[2])
        changed=image.copy()
        changed[60:66,457:470]=0
        self.assertFalse(self.reader.read(changed,self.b).sp_ready)
        changed[748:783,55:104]=0
        self.assertFalse(self.reader.read(changed,self.b).cpu_only)
        changed[820:880]=0
        self.assertEqual(self.reader.stable(image,self.b,changed,self.b),Situation())

    def test_mask_or_different_geometry(self):
        self.assertEqual(self.reader.read(self.image[:1000],self.b),Situation())
        guided=Board(self.b.field,self.b.hand,989,.93,(2,))
        self.assertEqual(self.reader.read(self.image,guided),Situation())
        self.assertFalse(self.reader.read(self.image//2,self.b).sp_ready)

    def test_timer_and_disabled_button(self):
        self.assertEqual(self.reader.ticks(self.image,self.b),5)
        self.image[722:736,257:308]=0
        self.assertEqual(self.reader.ticks(self.image,self.b),0)
        self.image[716:737]=0
        self.assertIsNone(self.reader.ticks(self.image,self.b))
        self.image[41:55,398:410]=20
        self.assertFalse(self.reader.read(self.image,self.b).sp_ready)

    def test_marker_probe_follows_the_board_without_changing_live_reads(self):
        with patch.object(self.reader,'trigger') as trigger:
            for anchor,shift in ((1013,21),(965,-20)):
                board=replace(self.b,y=anchor)
                image=np.zeros_like(self.image)
                image[700+shift:900+shift]=self.image[700:900]
                self.assertEqual(self.reader.marker_probe(image,board),
                                 (5,True,('unknown','attack','unknown','unknown')))
                with patch.object(self.reader,'_seats_and_slots') as seats:
                    self.assertEqual(self.reader.marker_ticks(image,board),5)
                    seats.assert_not_called()
                self.assertIsNone(self.reader.ticks(image,board))
                self.assertEqual(self.reader.read(image,board),Situation())
                image[748+shift:783+shift,55:104]=0
                image[722+shift:736+shift,257:308]=0
                self.assertEqual(self.reader.marker_probe(image,board)[:2],(0,False))
                self.assertEqual(self.reader.marker_ticks(image,board),0)
            trigger.assert_not_called()

    def test_marker_probe_rejects_in_band_guided_and_incomplete_samples(self):
        board=replace(self.b,y=1100)
        for probe in (self.reader.marker_probe,self.reader.marker_ticks):
            for y in (981,989,996,206,1198):
                self.assertIsNone(probe(self.image,replace(self.b,y=y)))
            self.assertIsNone(probe(self.image,replace(board,enabled=(2,))))
            self.assertIsNone(probe(self.image[:-1],board))
        self.assertEqual(self.reader.marker_probe(self.image,board),(None,False,('unknown',)*4))
        self.assertIsNone(self.reader.marker_ticks(self.image,board))

    def test_selection_and_banner_are_different(self):
        r=self.reader
        self.assertFalse(r.armed(self.image))
        self.assertFalse(r.cast_banner(self.image))
        self.image[37:56,411:524]=r.selected[:,:,None]
        self.assertTrue(r.armed(self.image))
        self.assertIsNone(r.trigger(self.image,1080,2400))
        self.assertFalse(r.cast_banner(self.image))
        self.image[:76]=0
        self.image[424:556,165:432]=r.banner[:,:,None]
        self.image[60:66,412:477]=(31,212,247)
        self.assertFalse(r.cast_banner(self.image))
        self.image[60:66,467:477]=0
        self.assertTrue(r.cast_banner(self.image))
        self.assertFalse(r.armed(self.image))
