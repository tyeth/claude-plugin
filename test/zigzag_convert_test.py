# SPDX-License-Identifier: Apache-2.0
"""The zigzag <-> Stitch Slop converter (skills/convert/zigzag_convert.py).

    python -m unittest discover -s test -p "*_test.py"

Synthetic files only: a real zigzag export carries the user's chat prompts.
zigzag's reading (ZigzagRules) follows its source: src/params.rs, src/svg.rs,
src/document/mod.rs (0.1.15). The Stitch Slop facts were checked against the
live app on 2026-11-30, including that a positive angle turns clockwise on
screen in both apps:
a converted project opens with each code `explicit` in params.describe and
everything else inherited; the app keeps unknown keys on objects through
open + download and drops them on the document; bean repeats are odd only.
"""

import copy
import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, '..', 'skills', 'convert', 'zigzag_convert.py')
sys.path.insert(0, os.path.dirname(SCRIPT))
import zigzag_convert as z  # noqa: E402

# Like zigzag's: shapes in mm, but drawn about (-50,-50), outside the viewBox,
# inside nested group transforms; sewing order (o=) differs from document order.
ZIGZAG_SVG = '''<svg data-zigzag="fabric=standard overlaps=1 hoop=100x100 machine=test" xmlns="http://www.w3.org/2000/svg"
  width="100mm" height="100mm" viewBox="-50 -50 100 100">
 <g transform="matrix(0.5 0 0 0.5 -100 -100)">
  <g transform="scale(2)">
   <path data-zigzag-prompt="a ring" id="Rim_satin_w=2.2_o=0" fill="none" stroke="#293133" stroke-width="2.2"
     d="M 90 50 A 40 40 0 1 1 10 50 A 40 40 0 1 1 90 50 Z"/>
   <path data-zigzag-prompt="a plate" id="Plate_fill_a=-18_s=0.4_u=0_o=3_stroke.satin_stroke.o=4" fill="#efe3b9"
     stroke="#293133" stroke-width="1.4" d="M 30 60 L 70 60 L 70 75 L 30 75 Z"/>
   <path id="Sky_fill_a=0_o=1" fill="#a8deeb" d="M 20 30 L 80 30 L 80 45 L 20 45 Z"/>
   <path id="Ring_word_satin_t=112233_o=2_type=font%3DArial%3Bsize%3D7_txt=OO_q=9" fill="#000"
     d="M 35 50 h 10 v 6 h -10 Z M 37 52 h 6 v 2 h -6 Z M 55 50 h 10 v 6 h -10 Z"/>
   <path id="Rope_run_l=1.8_r=2_o=5" fill="none" stroke="#ff0000" stroke-width="0.5" d="M 20 80 C 30 85 40 85 50 80"/>
   <path id="Stitch_run_l=1.5_r=1_o=6" fill="none" stroke="#00ff00" stroke-width="0.5" d="M 20 85 L 50 85"/>
   <path id="Neck_satin_ul=center_o=7" fill="none" stroke="#0000ff" stroke-width="1" d="M 60 80 L 70 85"/>
  </g>
 </g>
</svg>'''


def codes_by_shape(svg_text):
    """name -> (stitch type, settings, outline's type, outline's settings,
    flags, prompt): everything zigzag reads from a shape's id."""
    out = {}
    for el in ET.fromstring(svg_text).iter():
        if z._local(el.tag) == 'path':
            p = z.parse_zigzag_id(el.get('id'))
            out[p['name']] = (p['main']['kind'], p['main']['codes'], p['stroke']['kind'], p['stroke']['codes'],
                              sorted(p['main']['flags'] + p['stroke']['flags']), el.get('data-zigzag-prompt'))
    return out


def by_name(project):
    return {o['name']: o for o in project['objects']}


def near(a, b, eps=1e-3):
    return abs(a - b) <= eps


class ZigzagToProject(unittest.TestCase):
    def setUp(self):
        self.project, self.summary, self.report = z.svg_to_project(ZIGZAG_SVG, source_name='ring_badge.svg')
        self.objs = by_name(self.project)

    def test_project_shape(self):
        p = self.project
        self.assertEqual(p['format'], 'stitchslop-project')
        self.assertEqual(p['version'], 3)
        self.assertEqual(p['hoop'], {'w': 100, 'h': 100})
        self.assertEqual(p['optOrder'], [o['id'] for o in p['objects']])
        self.assertEqual(p['title'], 'Ring Badge')

    def test_sewing_order_follows_o_not_document_order(self):
        names = [o['name'] for o in self.project['objects']]
        self.assertEqual(names, ['Rim', 'Sky', 'Ring word 1', 'Ring word 2', 'Plate', 'Plate outline',
                                 'Rope', 'Stitch', 'Neck'])

    def test_kinds_become_treatments(self):
        t = {n: o['treatment'] for n, o in self.objs.items()}
        self.assertEqual(t['Rim'], 'satinStroke')          # satin on a stroke
        self.assertEqual(t['Sky'], 'tatami')               # fill
        self.assertEqual(t['Ring word 1'], 'satinArea')    # satin on a filled shape
        self.assertEqual(t['Plate outline'], 'satinStroke')  # stroke.satin
        self.assertEqual(t['Rope'], 'bean')                # r=2
        self.assertEqual(t['Stitch'], 'run')               # r=1

    def test_only_stated_codes_become_settings(self):
        self.assertEqual(self.objs['Sky']['params'], {'angleDeg': 0})
        self.assertNotIn('underlay', self.objs['Sky'])        # inherits the fabric's
        plate = self.objs['Plate']
        self.assertEqual(plate['params'], {'angleDeg': 162, 'rowSpacingMm': 0.4})  # -18 -> 0..180
        self.assertEqual(plate['underlay'], [])               # u=0
        self.assertEqual(self.objs['Ring word 1']['params'], {})

    def test_widths_colours_and_underlay(self):
        self.assertEqual(self.objs['Rim']['params'], {'widthMm': 2.2})
        self.assertEqual(self.objs['Plate outline']['params'], {'widthMm': 1.4})  # stroke-width x transform
        self.assertEqual(self.objs['Plate outline']['threadRgb'], '#293133')
        self.assertEqual(self.objs['Ring word 1']['threadRgb'], '#112233')        # t= overrides fill
        self.assertEqual(self.objs['Neck']['underlay'], [{'type': 'centerRun'}])
        self.assertEqual(self.objs['Rope']['params'], {'beanRepeats': 3, 'stitchLengthMm': 1.8})
        self.assertEqual(self.objs['Stitch']['params'], {'stitchLengthMm': 1.5})

    def test_holes_nest_inside_their_outline(self):
        first, second = self.objs['Ring word 1'], self.objs['Ring word 2']
        self.assertEqual(len(first['holes']) + len(second['holes']), 1)
        self.assertTrue(all(o['closed'] for o in (first, second)))

    def test_zigzag_drawing_is_centred_in_the_hoop(self):
        self.assertEqual(self.summary['placement'], 'centre')
        xs = [v[0] for o in self.project['objects'] for v in o['verts']]
        ys = [v[1] for o in self.project['objects'] for v in o['verts']]
        self.assertTrue(near((min(xs) + max(xs)) / 2, 50) and near((min(ys) + max(ys)) / 2, 50))
        self.assertTrue(near(max(xs) - min(xs), 80, 0.05))  # the rim: 80mm across, as drawn

    def test_curves_are_smooth_points_and_corners_sharp(self):
        rim = self.objs['Rim']['verts']
        self.assertTrue(all(len(v) == 4 and v[3] is True for v in rim[1:]))
        plate = self.objs['Plate']['verts']
        self.assertEqual(len(plate), 4)
        self.assertTrue(all(len(v) == 2 for v in plate))

    def test_what_has_no_setting_is_reported_and_kept(self):
        lines = '\n'.join(self.report.lines())
        self.assertIn('"q=9"', lines)
        self.assertIn('bean repeats 3', lines)
        self.assertIn('"machine=test"', lines)
        self.assertEqual(self.objs['Plate']['x-zigzag']['id'], 'Plate_fill_a=-18_s=0.4_u=0_o=3_stroke.satin_stroke.o=4')
        self.assertEqual(self.objs['Plate']['x-zigzag']['prompt'], 'a plate')
        self.assertIn('machine=test', self.objs['Sky']['x-zigzag']['header'])


def one_shape(body, defs=''):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">'
           f'{defs}{body}</svg>')
    project, summary, report = z.svg_to_project(svg)
    return project['objects'], report


SQUARE = 'd="M 20 20 L 60 20 L 60 60 L 20 60 Z"'


class ZigzagRules(unittest.TestCase):
    """zigzag's own reading of an SVG (its src/svg.rs and src/params.rs)."""

    def test_a_filled_shape_s_stroke_is_always_sewn(self):
        # No stroke.* settings: satin from 1mm wide, a run below.
        objs, _ = one_shape(f'<path id="Leaf_fill" fill="#00ff00" stroke="#000" stroke-width="1.5" {SQUARE}/>')
        self.assertEqual([(o['name'], o['treatment']) for o in objs], [('Leaf', 'tatami'), ('Leaf outline', 'satinStroke')])
        self.assertEqual(objs[1]['params'], {'widthMm': 1.5})
        objs, _ = one_shape(f'<path id="Leaf_fill" fill="#00ff00" stroke="#000" stroke-width="0.4" {SQUARE}/>')
        self.assertEqual(objs[1]['treatment'], 'run')

    def test_a_filled_shape_s_own_settings_are_not_its_outline_s(self):
        objs, _ = one_shape(f'<path id="Leaf_fill_a=30_w=0.8_stroke.run_stroke.l=2" fill="#0f0" stroke="#000" {SQUARE}/>')
        self.assertEqual(objs[0]['params'], {'angleDeg': 30})
        self.assertEqual((objs[1]['treatment'], objs[1]['params']), ('run', {'stitchLengthMm': 2}))

    def test_group_settings_reach_their_shapes_and_the_shape_wins(self):
        objs, _ = one_shape(f'<g id="Sea_a=30_s=0.5"><path id="Wave_a=60" fill="#00f" {SQUARE}/>'
                            f'<path id="Foam" fill="#fff" {SQUARE}/></g>')
        self.assertEqual(objs[0]['params'], {'angleDeg': 60, 'rowSpacingMm': 0.5})
        self.assertEqual(objs[1]['params'], {'angleDeg': 30, 'rowSpacingMm': 0.5})

    def test_more_stitch_types(self):
        cases = {
            'contour_s=0.5_l=2': ('contour', {'rowSpacingMm': 0.5, 'stitchLengthMm': 2}),
            'meander_s=3': ('meander', {'spacingMm': 3}),
            'blanket_w=2.5': ('motif', {'widthMm': 2.5, 'preset': 'estitch'}),
            'satin_border': ('satinStroke', {'widthMm': 2.0}),
            'fill_pc=0.2': ('tatami', {'angleDeg': 0, 'pullCompensationMm': 0.2}),
        }
        for code, (treatment, params) in cases.items():
            objs, _ = one_shape(f'<path id="S_{code}" fill="#123456" {SQUARE}/>')
            self.assertEqual((objs[0]['treatment'], objs[0]['params']), (treatment, params), code)

    def test_flags_and_points(self):
        objs, _ = one_shape(f'<path id="S_fill_hide=1_lock=1_trimbefore_st=0.25_en=0.5" fill="#123456" {SQUARE}/>')
        o = objs[0]
        self.assertEqual((o['visible'], o['locked'], o['connectors']), (False, True, {'autoCutMm': 0}))
        self.assertEqual((o['startAt'], o['endAt']), ([60, 20], [60, 60]))
        objs, _ = one_shape(f'<path id="S_skip" fill="#123456" {SQUARE}/>')
        self.assertFalse(objs[0]['visible'])

    def test_zigzag_s_fixed_defaults_are_said_outright(self):
        # An unset fill angle is 0 in zigzag (FILL_ANGLE), not a fabric's, so
        # it is written; fills are cut away under later ones (overlaps=1, also
        # zigzag's default) unless the header says overlaps=0.
        objs, _ = one_shape(f'<path id="Sky_fill" fill="#00f" {SQUARE}/>')
        self.assertEqual((objs[0]['params'], objs[0]['removeOverlaps']), ({'angleDeg': 0}, True))
        svg = (f'<svg data-zigzag="overlaps=0" xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" '
               f'viewBox="0 0 100 100"><path id="Sky_fill" fill="#00f" {SQUARE}/></svg>')
        self.assertFalse(z.svg_to_project(svg)[0]['objects'][0]['removeOverlaps'])
        # ... and the way back doesn't write the angle into an id that never said it.
        back = z.project_to_svg(z.svg_to_project(svg)[0])[0]
        self.assertEqual(codes_by_shape(back)['Sky'][1], {'o': '0'})

    def test_what_has_no_order_sews_last_in_document_order(self):
        # svg.rs sorts stably by o=, none last: an outline without stroke.o=
        # does not follow its fill.
        objs, _ = one_shape(f'<path id="A_fill_o=1" fill="#f00" stroke="#000" stroke-width="2" {SQUARE}/>'
                            f'<path id="B_fill_o=2" fill="#0f0" {SQUARE}/><path id="C_fill" fill="#00f" {SQUARE}/>')
        self.assertEqual([o['name'] for o in objs], ['A', 'B', 'A outline', 'C'])

    def test_start_goes_on_the_biggest_ring(self):
        objs, _ = one_shape('<path id="Two_fill_st=0" fill="#f00" '
                            'd="M 0 0 L 4 0 L 4 4 L 0 4 Z M 50 50 L 90 50 L 90 90 L 50 90 Z"/>')
        self.assertEqual([(o['startAt']) for o in objs], [None, [50, 50]])

    def test_satin_underlay_lists(self):
        line = 'fill="none" stroke="#000" stroke-width="3" d="M 10 10 L 50 10"'
        objs, _ = one_shape(f'<path id="S_satin_ul=center+contour" {line}/>')
        self.assertEqual(objs[0]['underlay'], [{'type': 'centerRun'}, {'type': 'edgeRun'}])
        objs, _ = one_shape(f'<path id="S_satin_ul=none" {line}/>')
        self.assertEqual(objs[0]['underlay'], [])
        objs, _ = one_shape(f'<path id="S_satin_u=0_ul=center" {line}/>')
        self.assertEqual(objs[0]['underlay'], [])  # u=0 wins, as in zigzag

    def test_fill_underlay_and_inset(self):
        # zigzag 0.1.19: fu= a fill's passes (walk: Stitch Slop's edgeRun; rows:
        # its tatami), ui= how far inside the edge the underlay runs.
        objs, _ = one_shape(f'<path id="S_fill_fu=walk+rows_ui=0.6" fill="#00f" {SQUARE}/>')
        self.assertEqual(objs[0]['underlay'], [{'type': 'edgeRun', 'insetMm': 0.6}, {'type': 'tatami'}])
        objs, _ = one_shape(f'<path id="S_fill_fu=none" fill="#00f" {SQUARE}/>')
        self.assertEqual(objs[0]['underlay'], [])
        svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">'
               f'<path id="S_fill_fu=w+r_ui=0.6_o=0" fill="#00f" {SQUARE}/></svg>')
        back = z.project_to_svg(z.svg_to_project(svg)[0])[0]
        self.assertEqual(codes_by_shape(back), codes_by_shape(svg))  # kept as written

    def test_hidden_elements_and_gradients(self):
        objs, _ = one_shape(f'<path id="Gone_fill" display="none" fill="#000" {SQUARE}/>'
                            f'<path id="Sky_fill" fill="url(#g)" {SQUARE}/>',
                            defs='<defs><linearGradient id="g"><stop offset="0" stop-color="#336699"/>'
                                 '<stop offset="1" stop-color="#ffffff"/></linearGradient></defs>')
        self.assertEqual([(o['name'], o['threadRgb']) for o in objs], [('Sky', '#336699')])

    def test_the_way_back_keeps_these(self):
        ids = ['S_contour_s=0.5_o=0', 'T_blanket_w=2.5_o=1', 'U_fill_pc=0.2_hide=1_lock=1_trimbefore_o=2',
               'V_satin_border_lean=10_o=3']
        body = ''.join(f'<path id="{i}" fill="#123456" {SQUARE}/>' for i in ids)
        svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="100mm" viewBox="0 0 100 100">{body}</svg>'
        project, _, _ = z.svg_to_project(svg)
        back, _, _ = z.project_to_svg(project)
        self.assertEqual(codes_by_shape(back), codes_by_shape(svg))


class ProjectToZigzag(unittest.TestCase):
    def setUp(self):
        self.project, _, _ = z.svg_to_project(ZIGZAG_SVG)

    def roundtrip(self, project, **kw):
        svg, summary, report = z.project_to_svg(project, **kw)
        return svg, summary, report

    def test_codes_prompts_and_header_come_back_as_written(self):
        svg, summary, _ = self.roundtrip(self.project)
        self.assertEqual(summary['paths'], 7)  # the two letters rejoin one path
        self.assertEqual(codes_by_shape(svg), codes_by_shape(ZIGZAG_SVG))
        self.assertEqual(ET.fromstring(svg).get('data-zigzag'), 'fabric=standard overlaps=1 hoop=100x100 machine=test')

    def test_notes_survive_what_the_app_strips(self):
        # The app drops ' " & < > from unknown keys' strings on open (checked
        # live). The note escapes them, so a prompt with "that's" survives.
        svg = ZIGZAG_SVG.replace('data-zigzag-prompt="a plate"', 'data-zigzag-prompt="that&apos;s &lt;it&gt; &amp; &quot;more&quot; 100%"')
        p, _, _ = z.svg_to_project(svg)
        note = by_name(p)['Plate']['x-zigzag']
        self.assertFalse(set('\'"&<>') & set(json.dumps(note['prompt'])[1:-1].replace('\\"', '')))
        app = json.loads(json.dumps(p))
        for o in app['objects']:  # what the app does to them
            for k in ('id', 'prompt', 'header'):
                if isinstance(o['x-zigzag'].get(k), str):
                    o['x-zigzag'][k] = ''.join(c for c in o['x-zigzag'][k] if c not in '\'"&<>')
        app.pop('x-zigzag')
        back, _, _ = z.project_to_svg(app)
        self.assertEqual(codes_by_shape(back)['Plate'][5], 'that\'s <it> & "more" 100%')
        self.assertEqual(codes_by_shape(back), codes_by_shape(svg))

    def test_after_the_app_drops_the_document_note(self):
        p = copy.deepcopy(self.project)
        p.pop('x-zigzag')
        svg, _, _ = self.roundtrip(p)
        self.assertEqual(codes_by_shape(svg), codes_by_shape(ZIGZAG_SVG))
        self.assertIn('machine=test', ET.fromstring(svg).get('data-zigzag'))

    def test_edits_in_the_app_rewrite_only_their_codes(self):
        p = copy.deepcopy(self.project)
        objs = by_name(p)
        objs['Plate']['params']['angleDeg'] = 45
        objs['Ring word 1']['threadRgb'] = objs['Ring word 2']['threadRgb'] = '#abcdef'
        del objs['Sky']['params']['angleDeg']  # back to inheriting
        out = codes_by_shape(self.roundtrip(p)[0])
        self.assertEqual(out['Plate'][1]['a'], '45')
        self.assertEqual(out['Plate'][1]['s'], '0.4')
        self.assertEqual(out['Ring word'][1]['t'], 'abcdef')
        self.assertEqual(out['Ring word'][1]['txt'], 'OO')
        self.assertNotIn('a', out['Sky'][1])

    def test_stitch_slop_project_comes_back_exactly(self):
        svg, _, _ = self.roundtrip(self.project)
        back, summary, _ = z.svg_to_project(svg)
        self.assertEqual(summary['restoredExactly'], 7)
        self.assertEqual(back['objects'], self.project['objects'])

    def test_a_shape_edited_outside_is_read_from_its_codes(self):
        svg, _, _ = self.roundtrip(self.project)
        svg = svg.replace('id="Sky_fill_a=0_o=1"', 'id="Sky_fill_a=30_o=1"')
        back, summary, report = z.svg_to_project(svg)
        self.assertEqual(summary['restoredExactly'], 6)
        self.assertEqual(by_name(back)['Sky']['params'], {'angleDeg': 30})
        self.assertIn('read from its codes', '\n'.join(report.lines()))


class StitchSlopProject(unittest.TestCase):
    PROJECT = {
        'format': 'stitchslop-project', 'version': 3, 'title': 'Koi', 'fabricIndex': -1,
        'currentThread': '#ff6600', 'canvasColor': None, 'units': 'mm', 'hoop': {'w': 130, 'h': 180},
        'texts': [], 'designs': [], 'origins': [], 'groups': [], 'font': None,
        'travelPlanOptions': {'interleave': False}, 'sequence': None, 'background': None, 'fonts': {},
        'objects': [
            {'id': 'o_1', 'name': 'Body', 'treatment': 'tatami', 'closed': True,
             'verts': [[40, 40, 0, True], [90, 50, 0, True], [80, 120, 0, True], [45, 110, 0, True]],
             'holes': [[[55, 70], [65, 70], [65, 80], [55, 80]]], 'angleLines': [], 'lines': [],
             'startAt': None, 'endAt': None, 'centerAt': None, 'optimize': True, 'threadRgb': '#ff6600',
             'params': {'angleDeg': 30, 'stitchLengthMm': 3, 'staggerRows': 4,
                        'gradient': {'stops': [{'rgb': '#ff6600', 't': 0}, {'rgb': '#ffffff', 't': 1}]}},
             'underlay': [{'type': 'tatami'}], 'removeOverlaps': False, 'coverBelow': False,
             'visible': True, 'locked': False},
            {'id': 'o_2', 'name': 'Fin', 'treatment': 'satinStroke', 'closed': False,
             'verts': [[50, 30], [60, 25, 0, True], [70, 30]], 'holes': [], 'angleLines': [], 'lines': [],
             'startAt': [50, 30], 'endAt': None, 'centerAt': None, 'optimize': False, 'threadRgb': '#ff992b',
             'params': {'widthMm': 1.3, 'spacingMm': 0.6}, 'removeOverlaps': False, 'coverBelow': False,
             'visible': True, 'locked': False},
            {'id': 'o_3', 'name': 'Ripple', 'treatment': 'bean', 'closed': False,
             'verts': [[20, 150], [60, 155], [100, 150]], 'holes': [], 'angleLines': [], 'lines': [],
             'startAt': None, 'endAt': None, 'centerAt': None, 'optimize': True, 'threadRgb': '#5e87ee',
             'params': {'stitchLengthMm': 1.5, 'beanRepeats': 5}, 'removeOverlaps': False,
             'coverBelow': False, 'visible': False, 'locked': False},
        ],
    }

    def setUp(self):
        self.p = copy.deepcopy(self.PROJECT)
        self.p['optOrder'] = [o['id'] for o in self.p['objects']]

    def test_lossless_through_svg(self):
        svg, _, _ = z.project_to_svg(self.p)
        back, summary, _ = z.svg_to_project(svg)
        self.assertEqual(summary['placement'], 'viewbox')
        self.assertEqual(back['objects'], self.p['objects'])
        for k in self.p:
            self.assertEqual(back.get(k), self.p[k], k)

    def test_zigzag_codes_written(self):
        svg, _, report = z.project_to_svg(self.p)
        c = codes_by_shape(svg)
        self.assertEqual(c['Body'][:2], ('fill', {'a': '30', 'l': '3', 'fu': 'rows', 'o': '0'}))  # its tatami underlay
        self.assertEqual(c['Fin'][:2], ('satin', {'s': '0.6', 'w': '1.3', 'st': '0', 'o': '1'}))  # startAt: its first point
        self.assertEqual(c['Ripple'][:2], ('run', {'l': '1.5', 'r': '5', 'hide': '1', 'o': '2'}))
        root = ET.fromstring(svg)
        self.assertEqual(root.get('viewBox'), '-65 -90 130 180')
        self.assertEqual(root.get('data-zigzag'), 'hoop=130x180')
        lines = '\n'.join(report.lines())
        self.assertIn('"gradient"', lines)

    def test_without_the_stash_the_stitching_still_comes_back(self):
        svg, _, _ = z.project_to_svg(self.p, stash=False)
        self.assertNotIn('data-stitchslop', svg)
        back, summary, _ = z.svg_to_project(svg)
        self.assertEqual(summary['placement'], 'viewbox')  # inside its viewBox: positions kept
        b = by_name(back)
        self.assertEqual(b['Body']['treatment'], 'tatami')
        self.assertEqual(b['Body']['params'], {'angleDeg': 30, 'stitchLengthMm': 3})
        self.assertEqual(len(b['Body']['holes']), 1)
        self.assertEqual(b['Fin']['params'], {'widthMm': 1.3, 'spacingMm': 0.6})
        self.assertEqual(b['Ripple']['treatment'], 'bean')
        self.assertEqual(b['Ripple']['params'], {'beanRepeats': 5, 'stitchLengthMm': 1.5})
        self.assertFalse(b['Ripple']['visible'])
        # Every original point lies on the converted outline.
        for o in self.p['objects']:
            got = b[o['name']]['verts']
            for v in o['verts']:
                self.assertLess(min(math.hypot(v[0] - g[0], v[1] - g[1]) for g in got), 0.01, o['name'])


class Geometry(unittest.TestCase):
    def bbox(self, d, m=z.IDENTITY):
        pts = [p for s in z.parse_path(d) for p in z.subpath_to_ring(s, m, 0.01)[0]]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return [round(v, 2) for v in (min(xs), min(ys), max(xs), max(ys))]

    def test_relative_and_shorthand_commands(self):
        self.assertEqual(self.bbox('m 10 10 h 20 v 10 h -20 z'), [10, 10, 30, 20])
        self.assertEqual(self.bbox('M0 0 Q 10 20 20 0 T 40 0'), [0, -10, 40, 10])
        self.assertEqual(self.bbox('M0 0 C 0 10 10 10 10 0 S 20 -10 20 0'), [0, -7.5, 20, 7.5])

    def test_arcs(self):
        self.assertEqual(self.bbox('M 10 0 A 10 10 0 1 1 -10 0 A 10 10 0 1 1 10 0 Z'), [-10, -10, 10, 10])
        self.assertEqual(self.bbox('M 0 0 a 5 5 0 0 1 10 0'), [0, -5, 10, 0])

    def test_shapes(self):
        for tag, attrs, box in [('rect', {'x': '1', 'y': '2', 'width': '3', 'height': '4'}, [1, 2, 4, 6]),
                                ('circle', {'cx': '5', 'cy': '5', 'r': '5'}, [0, 0, 10, 10]),
                                ('polygon', {'points': '0,0 4,0 4,3'}, [0, 0, 4, 3])]:
            self.assertEqual(self.bbox(z.shape_to_path(ET.Element(tag, attrs), tag)), box, tag)

    def test_transforms_compose(self):
        m = z.mat_mul(z.parse_transform('translate(10,0)'), z.parse_transform('rotate(90) scale(2)'))
        x, y = z.mat_apply(m, (1, 0))
        self.assertTrue(near(x, 10) and near(y, 2))
        self.assertTrue(near(z.mat_scale(m), 2))

    def test_ids_read_as_zigzag_reads_them(self):
        # Spaces, commas and semicolons separate too; the last stitch type wins
        # (so a name word that is a stitch type is one); Illustrator escapes.
        p = z.parse_zigzag_id('home_run_fill_a=1,o=2')
        self.assertEqual((p['name'], p['main']['kind'], p['main']['codes']), ('home', 'fill', {'a': '1', 'o': '2'}))
        p = z.parse_zigzag_id('Leaf satin w_x3D_3 stroke.run stroke.l=2 border #2')
        self.assertEqual((p['name'], p['main']['kind'], p['main']['codes'], p['main']['flags']),
                         ('Leaf', 'satin', {'w': '3'}, ['border']))
        self.assertEqual((p['stroke']['kind'], p['stroke']['codes'], p['extra']), ('run', {'l': '2'}, ['#2']))
        self.assertFalse(z.has_settings(z.parse_zigzag_id('path12')))
        self.assertEqual(z.settings_of(z.parse_zigzag_id('x_angle=5_tatami')['main']), {'kind': 'fill', 'a': '5'})

    def test_ids_written_read_back_the_same(self):
        main = {'kind': 'run', 'kind_token': 'run', 'codes': {'txt': 'a_b;c d', 'ul': 'center+contour', 'o': '1'},
                'flags': ['trimbefore']}
        p = z.parse_zigzag_id(z.make_zigzag_id('A run fill', main))
        self.assertEqual(p['name'], 'A run fill')  # written run-, fill-: zigzag would read them as types
        self.assertEqual(p['main']['kind'], 'run')
        self.assertEqual(p['main']['codes']['ul'], 'center+contour')
        self.assertEqual(p['main']['codes']['txt'], 'a%5Fb%3Bc%20d')  # escaped, never split
        self.assertEqual(p['main']['flags'], ['trimbefore'])


class ThreadLists(unittest.TestCase):
    """Sewing in the spools on the shelf: a thread list, matched by CIEDE2000."""

    LIST = {'name': 'Shelf', 'threads': [
        {'no': '1394', 'drawer': 'bottom', 'brother': '027'},
        {'no': '0881', 'drawer': 'bottom', 'brother': '17'},
        {'no': '7000', 'hex': '#ed171f'},
        {'no': '1399', 'note': 'no colour yet'},
    ]}

    def load(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'shelf.json')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(self.LIST, f)
            return z.load_threads(path)

    def test_delta_e_matches_sharma_s_test_data(self):
        for a, b, want in [((50, 2.6772, -79.7751), (50, 0, -82.7485), 2.0425),
                           ((50, 2.49, -0.001), (50, -2.49, 0.0009), 7.1792),
                           ((50, 2.5, 0), (73, 25, -18), 27.1492),
                           ((90.9257, -0.5406, -0.9208), (88.6381, -0.8985, -0.7239), 1.5381)]:
            self.assertAlmostEqual(z.delta_e2000_lab(a, b), want, places=4)

    def test_a_spool_s_colour_comes_from_its_brother_match_or_hex(self):
        name, threads = self.load()
        got = {t['no']: t['hex'] for t in threads}
        self.assertEqual(got, {'1394': '#e3f35b', '0881': '#a8deeb', '7000': '#ed171f', '1399': None})

    def test_guessed_colours_wait_for_confirmation(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'shelf.json')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump({'threads': [{'no': 'A', 'hex': '#ff0000', 'confidence': 'low'},
                                       {'no': 'B', 'hex': '#00ff00', 'confidence': 'medium'},
                                       {'no': 'C', 'hex': '#0000ff'}]}, f)
            _, ts = z.load_threads(path)
            self.assertEqual([(t['no'], t['hex'], t.get('unconfirmed', False)) for t in ts],
                             [('A', None, True), ('B', '#00ff00', False), ('C', '#0000ff', False)])
            self.assertEqual(ts[0]['proposedHex'], '#ff0000')
            _, ts = z.load_threads(path, 'low')
            self.assertEqual(ts[0]['hex'], '#ff0000')
            _, ts = z.load_threads(path, 'high')
            self.assertEqual([t['hex'] for t in ts], [None, None, '#0000ff'])

    def test_colours_snap_to_close_spools_and_far_ones_are_left(self):
        _, threads = self.load()
        objs = [{'threadRgb': '#a9dfec', 'params': {}},                     # sky: 0881
                {'threadRgb': '#ffffff', 'params': {}},                     # nothing near
                {'threadRgb': '#ff0000', 'params': {'gradient': {'stops': [{'rgb': '#e3f35c'}]}}}]
        rows = z.match_threads(objs, threads, apply=True)
        self.assertEqual([o['threadRgb'] for o in objs], ['#a8deeb', '#ffffff', '#ed171f'])
        self.assertEqual(objs[2]['params']['gradient']['stops'][0]['rgb'], '#e3f35b')
        self.assertEqual(objs[2]['x-thread'], {'no': ['7000', '1394']})
        self.assertNotIn('x-thread', objs[1])
        self.assertEqual([r['close'] for r in rows if r['colour'] == '#ffffff'], [False])

    def test_the_converter_sews_in_the_list_s_spools(self):
        with tempfile.TemporaryDirectory() as d:
            src, shelf = os.path.join(d, 'badge.svg'), os.path.join(d, 'shelf.json')
            with open(src, 'w', encoding='utf-8') as f:
                f.write(ZIGZAG_SVG)
            with open(shelf, 'w', encoding='utf-8') as f:
                json.dump(self.LIST, f)
            r = subprocess.run([sys.executable, '-I', SCRIPT, 'to-stitchslop', src, '--threads', shelf],
                               capture_output=True, text=True, encoding='utf-8')
            out = json.loads(r.stdout)
            self.assertEqual(out['threads']['withoutColour'], ['1399'])
            self.assertIn('7000', out['threads']['spoolsUsed'])          # the rope's #ff0000
            self.assertTrue(any('no colour yet' in w for w in out['warnings']))
            r = subprocess.run([sys.executable, '-I', SCRIPT, 'threads', shelf, src],
                               capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(json.loads(r.stdout)['spools'], 4)


class Recolour(unittest.TestCase):
    """A zigzag SVG with only its colours changed, to a thread list's spools."""

    def test_only_colours_change(self):
        threads = [{'no': 'A', 'hex': '#ed171f'}, {'no': 'B', 'hex': '#0b3d91'}, {'no': 'W', 'hex': '#f0f0f0'}]
        svg = ('<svg xmlns="http://www.w3.org/2000/svg"><path id="Plate_fill_t=ee1820_o=1" fill="#EFE3B9" d="M0 0"/>'
               '<path id="Sea_fill" style="fill:#0c3e92;stroke:#00ff00" d="M0 0"/></svg>')
        out, rows = z.recolour_svg(svg, threads, use={'#efe3b9': 'W'})
        self.assertIn('id="Plate_fill_t=ed171f_o=1"', out)       # the thread code in the id: nearest spool
        self.assertIn('fill="#f0f0f0"', out)                     # chosen by hand
        self.assertIn('fill:#0b3d91;stroke:#00ff00', out)        # nearest; a far colour is kept
        self.assertEqual({r['colour']: r.get('no') for r in rows},
                         {'#ee1820': 'A', '#efe3b9': 'W', '#0c3e92': 'B', '#00ff00': None})
        with self.assertRaises(z.ConvertError):
            z.recolour_svg(svg, threads, use={'#efe3b9': 'nope'})

    def test_single_shapes_by_name_or_id(self):
        threads = [{'no': 'G', 'hex': '#0f9d65'}, {'no': 'D', 'hex': '#00673e'}]
        svg = ('<svg xmlns="http://www.w3.org/2000/svg"><path id="Hill_fill_o=1" fill="#008777" d="M0 0"/>'
               '<path id="Field_fill_t=008777_o=2" fill="#008777" d="M0 0"/>'
               '<path id="trace_0_fill_o=3" fill="#008777" d="M0 0"/><path id="trace_0_fill_o=4" fill="#008777" d="M0 0"/></svg>')
        out, _ = z.recolour_svg(svg, threads, use={'#008777': 'G'}, shapes={'Hill': 'D', 'trace_0_fill_o=4': 'D'})
        self.assertIn('id="Hill_fill_o=1" fill="#00673e"', out)            # the shape's own spool
        self.assertIn('id="Field_fill_t=0f9d65_o=2" fill="#0f9d65"', out)  # the rest of its colour: the colour's
        self.assertIn('id="trace_0_fill_o=3" fill="#0f9d65"', out)
        self.assertIn('id="trace_0_fill_o=4" fill="#00673e"', out)         # by id, where names repeat
        with self.assertRaises(z.ConvertError) as e:                       # a shared name is refused
            z.recolour_svg(svg, threads, shapes={'trace 0': 'D'})
        self.assertIn('trace_0_fill_o=3', str(e.exception))


class CommandLine(unittest.TestCase):
    def run_cli(self, *args):
        r = subprocess.run([sys.executable, '-I', SCRIPT, *args], capture_output=True, text=True, encoding='utf-8')
        return r.returncode, json.loads(r.stdout)

    def test_both_directions_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'badge.svg')
            with open(src, 'w', encoding='utf-8') as f:
                f.write(ZIGZAG_SVG)
            code, out = self.run_cli('to-stitchslop', src)
            self.assertEqual(code, 0)
            self.assertTrue(out['wrote'].endswith('badge.stitchslop'))
            self.assertEqual(out['objects'], 9)
            code, out = self.run_cli('to-stitchslop', src)
            self.assertEqual(code, 1)
            self.assertIn('--overwrite', out['error'])
            code, out = self.run_cli('to-svg', os.path.join(d, 'badge.stitchslop'), '-o', os.path.join(d, 'back.svg'))
            self.assertEqual((code, out['paths']), (0, 7))
            code, out = self.run_cli('inspect', src)
            self.assertEqual(out['kinds'], {'satin': 3, 'fill': 2, 'run': 2, 'stroke.satin': 1})

    def test_not_an_svg(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, 'x.svg')
            with open(src, 'w', encoding='utf-8') as f:
                f.write('{"format": "something"}')
            code, out = self.run_cli('to-stitchslop', src)
            self.assertEqual(code, 1)
            self.assertFalse(out['ok'])


if __name__ == '__main__':
    unittest.main()
