import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
import torch

from backend import small_model
from backend.direct_gpu import BeatricePipeline
from backend.model_tools import inspect_model
from backend.realtime import Realtime
from backend.small_model import HOP, SmallModel, SmallPipeline, is_small_model, pipeline_class


def untrained():
    torch.manual_seed(3)
    return SmallModel()


class SmallModelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.path = Path(cls.folder.name)/'voice.pt'
        torch.save(untrained().state_dict(), cls.path)
        cls.config = {'beatrice_model': str(cls.path), 'beatrice_pitch': 14, 'input_gain': 0, 'gain': 0}

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def test_recognises_only_its_own_files(self):
        other = Path(self.folder.name)/'other.pt'
        torch.save({'h': {}, 'net_g': {}}, other)
        text = Path(self.folder.name)/'text.pt'
        text.write_bytes(b'coarse_hint.weight fine_noise.weight extra_gru.weight_ih_l0')
        self.assertTrue(is_small_model(self.path))
        for value in (other, text, Path(self.folder.name)/'missing.pt', '', None, 'voice.toml'):
            self.assertFalse(is_small_model(value), value)
        self.assertIs(pipeline_class(self.config), SmallPipeline)
        self.assertIs(pipeline_class({'beatrice_model': str(other)}), BeatricePipeline)
        self.assertEqual(inspect_model(str(self.path))['kind'], 'small')
        self.assertFalse(inspect_model(str(self.path))['train_required'])

    def test_rejects_damaged_weights(self):
        weights = untrained().state_dict()
        broken = Path(self.folder.name)/'broken.pt'
        torch.save({**weights, 'pitch.bias': weights['pitch.bias'][:10]}, broken)
        with self.assertRaisesRegex(ValueError, '読み込めません'):
            SmallModel(broken)
        torch.save({**weights, 'pitch.bias': weights['pitch.bias']*float('nan')}, broken)
        with self.assertRaisesRegex(ValueError, '異常な値'):
            SmallModel(broken)

    def test_streams_ten_millisecond_blocks_and_resets(self):
        pipeline = SmallPipeline(self.config)
        voice = .2*np.sin(2*np.pi*200*np.arange(HOP*20)/48000).astype(np.float32)
        def run():
            torch.manual_seed(5)
            return np.concatenate([pipeline.convert(voice[i:i+HOP]) for i in range(0, len(voice), HOP)])
        first, carried = run(), run()
        pipeline.reset()
        self.assertEqual(first.shape, voice.shape)
        self.assertTrue(np.isfinite(first).all())
        self.assertFalse(np.array_equal(first, carried))
        np.testing.assert_array_equal(run(), first)
        self.assertEqual(pipeline.stats['lookback_ms'], 40)
        for bad in (np.zeros(3840), np.full(HOP, np.nan)):
            with self.assertRaises(ValueError):
                pipeline.convert(bad)

    def test_a_slow_computer_is_told_before_starting(self):
        pipeline = SmallPipeline(self.config)
        with patch.object(pipeline, 'run_silence', return_value=[12.]*60), self.assertRaisesRegex(ValueError, 'リアルタイム'):
            pipeline.warmup(threading.Event())

    def test_live_run_catches_up_without_skipping(self):
        """After a stall every block is still converted, in order, and the voice returns to its time slot."""
        order, events = [], []

        class Pipeline(SmallPipeline):
            def __init__(self, config, notify=None, model=None):
                super().__init__(config, model=untrained())
            def reset(self):
                super().reset()
                order.append('reset')
            def warmup(self, stop_event):
                order.clear()
            def convert(self, audio):
                if len(order) == 20:
                    time.sleep(.12)
                order.append(int(round(float(audio[0])*1e4)))
                self.stats = dict(ms=1., rms=.1, silent=False, clip=0, peak=.1, alignment_ms=0., lookback_ms=40.)
                return np.full(HOP, .1, np.float32)

        class Stream:
            latency, active = (.01, .01), True
            def __init__(self, callback, blocksize, channels, **_):
                self.callback, self.blocksize, self.channels = callback, blocksize, channels
                self.done = threading.Event()
            def start(self):
                self.thread = threading.Thread(target=self.feed, daemon=True)
                self.thread.start()
            def feed(self):
                begun = time.perf_counter()
                for i in range(60):
                    out = np.zeros((self.blocksize, self.channels[1]), np.float32)
                    self.callback(np.full((self.blocksize, 1), i*1e-4, np.float32), out, self.blocksize, None, None)
                    time.sleep(max(0, begun+(i+1)*.01-time.perf_counter()))
                self.last = out
                self.done.set()
            def abort(self): pass
            def close(self): pass

        streams = []
        def open_stream(**options):
            streams.append(Stream(**options))
            return streams[-1]
        available = [dict(id=1, name='Mic', host='Windows WASAPI', inputs=1, outputs=0, rate=48000),
                     dict(id=2, name='Speaker', host='Windows WASAPI', inputs=0, outputs=2, rate=48000)]
        engine = Realtime(events.append)
        with patch('backend.small_model.SmallPipeline', Pipeline), patch('backend.realtime.devices', return_value=available), \
             patch('backend.realtime.audio_settings', return_value=(None, None)), patch('sounddevice.query_devices', return_value={'max_output_channels': 2}), \
             patch('sounddevice.Stream', open_stream), patch('sys.stderr'):
            engine.start({**self.config, 'input': 1, 'input_name': 'Mic', 'output': 2, 'output_name': 'Speaker'})
            deadline = time.monotonic()+20
            while (not streams or not streams[0].done.is_set()) and time.monotonic() < deadline:
                time.sleep(.01)
            time.sleep(.05)
            engine.stop()
            engine.thread.join(10)
        running = next(event for event in events if event.get('state') == 'running')
        self.assertEqual((running['budget_ms'], running['schedule_ms'], running['supports_formant']), (10, 20, False))
        self.assertEqual(order, list(range(60)))
        self.assertFalse([event for event in events if event['type'] == 'error'])
        np.testing.assert_allclose(streams[0].last, .1, atol=1e-6)
        json.dumps(running)


if __name__ == '__main__':
    unittest.main()
