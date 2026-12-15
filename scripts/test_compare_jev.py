from unittest import TestCase
from unittest.mock import Mock
import json
from scripts.compare_jev import prepare,query,API


def sample():
    return dict(hand=['6','10','J','K'],field=['7','8','9'],enabled=[1,2,3,4],
                situation={'skills':['none','attack','none','unknown']},
                device='sensitive',action={'op':'swipe','x':971},
                player_name='private name',screen='image bytes',utc='timestamp')


class Shadow(TestCase):
    def test_only_facts_leave_the_parser(self):
        packet,local=prepare(sample())
        self.assertEqual(local,{'slot':2,'reason':'skill'})
        raw=json.dumps(packet)
        for key in ['sensitive','swipe','private name','image bytes','timestamp','971']:
            self.assertNotIn(key,raw)
        self.assertEqual(len(packet['questions']['play']['criteria']),4)
        self.assertEqual(set(packet),{'model','state','questions'})

    def test_unknown_cards_and_text_are_rejected(self):
        for key,val in [('hand',['6','6','2','A']),('enabled',[2]),('team','data'),
                        ('situation',{'skills':['unknown','data','heal','unknown']})]:
            with self.assertRaises(ValueError):
                prepare(dict(sample(),**{key:val}))

    def test_no_permissions_for_model_output(self):
        fake=Mock()
        fake.post.return_value.status_code=200
        def answer(choice,confidence):
            fake.post.return_value.json.return_value={'answers':{'play':{
                'type':'choice','choice':choice,'confidence':confidence}}}
            return query(fake,'example',prepare(sample())[0])
        self.assertEqual(answer('slot_2',.91)['slot'],2)
        self.assertEqual(fake.post.call_args.args[0],API)
        self.assertFalse(fake.post.call_args.kwargs['allow_redirects'])
        for choice,confidence in [('tap',1.),('slot_5',1.),('slot_1',float('nan')),('slot_1',True)]:
            with self.assertRaises(ValueError):answer(choice,confidence)
