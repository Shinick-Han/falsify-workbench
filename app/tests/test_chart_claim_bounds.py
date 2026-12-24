"""Synthetic native-vector, hybrid and raster PDFs for the chart claim bounds."""
from fractions import Fraction
import itertools
from pathlib import Path
import sys
import unittest

import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'local'))
import chart_claim_bounds as bounds
from chart_claim_bounds import CONDITIONAL, CONSISTENT, NOT_EVALUABLE, PROVEN

BLUE, RED, GREEN, BLACK = (0, .3, .8), (.8, .1, 0), (0, .6, .2), (0, 0, 0)
AREA = (40, 40, 360, 330)


class Chart:
    """A 400 x 400 page with a plot area of x 100..300 and y 100..300."""

    def __init__(self):
        self.doc = pymupdf.open()
        self.page = self.doc.new_page(width=400, height=400)

    def y_axis(self, ticks, side='left', lines=True, drop=3):
        """ticks: {page y: text}. A label's vertical middle sits near its tick."""
        for y, text in ticks.items():
            x = 92 - pymupdf.get_text_length(text, fontsize=8) if side == 'left' else 308
            self.page.insert_text((x, y + drop), text, fontsize=8)
            if lines:
                a, b = (95, 100) if side == 'left' else (300, 305)
                self.page.draw_line((a, y), (b, y), width=.8)
        x = 100 if side == 'left' else 300
        self.page.draw_line((x, 95), (x, 305), width=.8)
        return self

    def log_axis(self, decades):
        for y, power in decades.items():
            self.page.insert_text((78, y + 3), '10', fontsize=8)
            self.page.insert_text((87.2, y - 1), str(power), fontsize=5.6)
            self.page.draw_line((95, y), (100, y), width=.8)
        return self

    def x_axis(self, ticks):
        for x, text in ticks.items():
            self.page.insert_text((x - pymupdf.get_text_length(text, fontsize=8) / 2, 317), text, fontsize=8)
            self.page.draw_line((x, 300), (x, 305), width=.8)
        self.page.draw_line((100, 300), (300, 300), width=.8)
        return self

    def bar(self, x, top, bottom, label=None, color=BLUE, **style):
        self.page.draw_rect((x, top, x + 30, bottom), fill=color, color=style.pop('stroke', None), **style)
        if label:
            self.page.insert_text((x + 15 - pymupdf.get_text_length(label, fontsize=8) / 2, 317), label, fontsize=8)
        return self

    def curve(self, points, color, **style):
        self.page.draw_polyline(points, color=color, width=1, **style)
        return self

    def whisker(self, x, top, bottom):
        self.page.draw_line((x, top), (x, bottom), width=.6)
        for y in (top, bottom):
            self.page.draw_line((x - 3, y), (x + 3, y), width=.6)
        return self

    def legend(self, *entries, line=False):
        for row, (label, color) in enumerate(entries):
            y = 60 + 12 * row
            if line:
                self.page.draw_line((230, y), (245, y), color=color, width=1)
            else:
                self.page.draw_rect((235, y - 3, 245, y + 3), fill=color, color=None)
            self.page.insert_text((250, y + 3), label, fontsize=8)
        return self

    def image(self, box):
        pixmap = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 8, 8))
        pixmap.clear_with(120)
        self.page.insert_image(box, pixmap=pixmap, keep_proportion=False)
        return self

    def panels(self, rotation=0):
        box = pymupdf.Rect(AREA)
        self.page.set_rotation(rotation)
        item = dict(id='fig', pageIndex=0, caption='Figure 1. Data', bbox=list(box * self.page.rotation_matrix))
        return bounds.extract_vector_chart_bounds(self.doc.tobytes(), [item])


LINEAR = {100: '100', 200: '50', 300: '0'}
PERCENT = {100: '100%', 200: '50%', 300: '0%'}
UPSIDE_DOWN = {100: '0', 150: '25', 200: '50', 300: '100'}
DECADES = {120: 3, 180: 2, 240: 1, 300: 0}


class ChartClaimBoundsTests(unittest.TestCase):
    def check(self, panels, verdict, reason=None, **claim):
        result = bounds.verify_chart_claim(claim, panels)
        self.assertEqual((result['verdict'], result['reason']), (verdict, reason), (claim, result))
        return result

    def bar_values(self, panel, label, series=None):
        mark, = [m for m in panel['marks'] if m.get('label') == label and series in (None, m['style'][0])]
        return mark['values']['left']

    def assertEncloses(self, interval, value, width):
        self.assertTrue(interval.contains(Fraction(value)), (interval, value))
        self.assertLess(interval.width, width)

    def test_01_label_only_axis_keeps_the_glyph_offset(self):
        chart = Chart()
        for y, text in {50: '100', 150: '50', 250: '0'}.items():
            chart.page.insert_text((70, y), text, fontsize=10)
        chart.page.draw_rect((130, 150, 160, 250), fill=BLUE, color=None)
        chart.page.insert_text((142, 268), 'A', fontsize=8)
        panels = bounds.extract_vector_chart_bounds(
            chart.doc.tobytes(), [dict(id='fig', pageIndex=0, bbox=[40, 30, 300, 280])])
        self.check(panels, CONSISTENT, valueRaw='50.0', barLabel='A')
        self.check(panels, PROVEN, valueRaw='75.0', barLabel='A')
        tall = Chart()
        for y, text in LINEAR.items():
            tall.page.insert_text((70, y + 3), text, fontsize=8)
        tall.page.draw_rect((130, 110, 160, 300), fill=BLUE, color=None)   # not a plot background
        self.check(tall.panels(), CONSISTENT, valueRaw='95')
        # The label center misses the tick by about 3 pt, so half the label height is the position error.
        self.assertGreater(panels[0]['leftAxis'].slack, 5)

    def test_02_linear_bars_with_tick_lines(self):
        chart = Chart().y_axis(PERCENT).bar(130, 175.2, 300, 'A').bar(210, 218, 300, 'B', stroke=(0, 0, 0), width=1)
        for rotation in (0, 90, 180, 270):
            with self.subTest(rotation=rotation):
                panels = chart.panels(rotation)
                self.assertEncloses(self.bar_values(panels[0], 'A')['cumVal'], '62.4', .7)
                self.assertEncloses(self.bar_values(panels[0], 'B')['cumVal'], '41', 1.1)
                self.check(panels, CONSISTENT, valueRaw='62.4%', barLabel='A')
                self.check(panels, PROVEN, valueRaw='64.0%', barLabel='A')
        self.check(panels, CONSISTENT, valueRaw='62.4', barLabel='A', panelId='1')
        self.check(panels, CONSISTENT, valueRaw='62.4%', metricKind='max')
        self.check(panels, PROVEN, valueRaw='62.4%', metricKind='min')
        self.check(panels, NOT_EVALUABLE, 'unit_mismatch', valueRaw='0.62', barLabel='A')
        self.check(panels, NOT_EVALUABLE, 'unmatched_series', valueRaw='62.4%', barLabel='C')
        self.check(panels, NOT_EVALUABLE, 'ambiguous_series', valueRaw='62.4%')
        self.check(panels, NOT_EVALUABLE, 'claim_not_numeric', valueRaw='about half', barLabel='A')

    def test_02b_units_follow_the_axis(self):
        share = Chart().y_axis({100: '1.0', 200: '0.5', 300: '0.0'}).bar(130, 200, 300, 'A').panels()
        self.check(share, CONSISTENT, valueRaw='50%', barLabel='A')
        self.check(share, CONSISTENT, valueRaw='0.50', barLabel='A')
        self.check(share, PROVEN, valueRaw='60%', barLabel='A')
        self.check(share, NOT_EVALUABLE, 'unit_mismatch', valueRaw='50', barLabel='A')
        plain = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A')
        self.check(plain.panels(), NOT_EVALUABLE, 'unit_mismatch', valueRaw='50%', barLabel='A')
        plain.page.insert_text((70, 90), '×10^3', fontsize=8)
        self.check(plain.panels(), NOT_EVALUABLE, 'axis_multiplier', valueRaw='50', barLabel='A')

    def test_03_log_axis(self):
        panels = Chart().log_axis(DECADES).bar(130, 180, 300, 'A').bar(210, 210, 300, 'B').panels()
        axis = panels[0]['leftAxis']
        self.assertEqual((axis.scale, [t.lo for _, t in axis.ticks]), ('log', [3, 2, 1, 0]))
        self.assertEncloses(self.bar_values(panels[0], 'A')['cumVal'], 100, 5)
        self.check(panels, CONSISTENT, valueRaw='100', barLabel='A')
        self.check(panels, PROVEN, valueRaw='150', barLabel='A')
        self.check(panels, CONSISTENT, valueRaw='31.6', barLabel='B')
        self.check(panels, PROVEN, valueRaw='55', barLabel='B')   # the linear midpoint of 10 and 100
        for raw in ('0', '-5'):
            self.check(panels, NOT_EVALUABLE, 'nonpositive_on_log_axis', valueRaw=raw, barLabel='A')

    def test_04_inverted_axis_with_hanging_bars(self):
        panels = Chart().y_axis(UPSIDE_DOWN).bar(130, 100, 180, 'A').bar(210, 100, 250, 'B').panels()
        self.assertTrue(panels[0]['leftAxis'].rising)
        self.check(panels, CONSISTENT, valueRaw='40', barLabel='A')
        self.check(panels, PROVEN, valueRaw='60', barLabel='A')
        self.check(panels, CONSISTENT, valueRaw='75', barLabel='B')

    def test_04b_equal_bars_diverging_bars_and_floating_boxes(self):
        equal = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').bar(210, 200, 300, 'B').panels()
        self.check(equal, CONSISTENT, valueRaw='50', barLabel='B')
        signed = Chart().y_axis({100: '50', 200: '0', 300: '-50'}).bar(130, 160, 200, 'A').bar(210, 200, 260, 'B')
        self.check(signed.panels(), CONSISTENT, valueRaw='20', barLabel='A')
        self.check(signed.panels(), CONSISTENT, valueRaw='-30', barLabel='B')
        self.check(signed.panels(), PROVEN, valueRaw='30', barLabel='B')
        boxes = Chart().y_axis(LINEAR).bar(130, 150, 220, 'A').bar(210, 170, 220, 'B').panels()
        self.check(boxes, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='90', barLabel='A')

    def test_05_dual_axis(self):
        right = {100: '10', 200: '5', 300: '0'}
        panels = Chart().y_axis(LINEAR).y_axis(right, side='right').bar(130, 220, 300, 'A').panels()
        self.assertTrue(panels[0]['dualAxis'])
        self.check(panels, CONDITIONAL, 'dual_axis', valueRaw='4.0', barLabel='A')
        self.check(panels, PROVEN, valueRaw='4.0', barLabel='A', axisSide='left')
        self.check(panels, CONSISTENT, valueRaw='4.0', barLabel='A', axisSide='right')
        self.check(panels, PROVEN, valueRaw='7.0', barLabel='A')
        single = Chart().y_axis(LINEAR).bar(130, 220, 300, 'A').panels()
        self.check(single, NOT_EVALUABLE, 'axis_unavailable', valueRaw='4.0', barLabel='A', axisSide='right')

    def test_05b_side_by_side_plots_are_not_one_dual_axis(self):
        chart = Chart().y_axis(LINEAR).y_axis({100: '10', 200: '5', 300: '0'}, side='right')
        panels = chart.bar(130, 220, 300, 'A').bar(325, 150, 300, 'B').panels()
        self.check(panels, NOT_EVALUABLE, 'multiple_panels', valueRaw='4.0', barLabel='A')

    def stacked(self, chart, *edges):
        for (near, far), color in zip(zip(edges, edges[1:]), (BLUE, RED)):
            chart.bar(130, min(near, far), max(near, far), 'A' if color == BLUE else None, color=color)
        return chart.legend(('Low', BLUE), ('High', RED)).panels()

    def test_06_stacked_bars(self):
        charts = [('linear', self.stacked(Chart().y_axis(LINEAR), 300, 260, 200), 20, 30, 50),
                  ('log', self.stacked(Chart().log_axis(DECADES), 300, 240, 180), 10, 90, 100),
                  ('inverted', self.stacked(Chart().y_axis(UPSIDE_DOWN), 100, 140, 200), 20, 30, 50)]
        for name, panels, low, segment, total in charts:
            with self.subTest(name):
                values = self.bar_values(panels[0], 'A', RED)
                self.assertEncloses(values['segment'], segment, 7)
                self.assertEncloses(values['cumVal'], total, 7)
                self.assertGreaterEqual(values['segment'].lo, 0)
                claim = dict(barLabel='A', seriesLabel='High')
                self.check(panels, CONDITIONAL, 'stacked_bar_reading', valueRaw=str(segment), **claim)
                self.check(panels, CONDITIONAL, 'stacked_bar_reading', valueRaw=str(total), **claim)
                self.check(panels, PROVEN, valueRaw='70', **claim)
                self.check(panels, NOT_EVALUABLE, 'ambiguous_series', valueRaw=str(total), barLabel='A')
        self.check(charts[0][1], CONSISTENT, valueRaw='20', barLabel='A', seriesLabel='Low')

    def test_07_error_bars(self):
        normal = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').whisker(145, 190, 210).panels()
        hanging = Chart().y_axis(UPSIDE_DOWN).bar(130, 100, 200, 'A').whisker(145, 190, 210).panels()
        for name, panels in (('normal', normal), ('inverted', hanging)):
            with self.subTest(name):
                values = self.bar_values(panels[0], 'A')
                self.assertEncloses(values['upperErr'], 5, 2)
                self.assertEncloses(values['lowerErr'], 5, 2)
                self.check(panels, CONSISTENT, valueRaw='50', errorMarginRaw='5', barLabel='A')
                self.check(panels, PROVEN, valueRaw='50', errorMarginRaw='15', barLabel='A')
                self.check(panels, PROVEN, valueRaw='70', errorMarginRaw='5', barLabel='A')
        plain = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').panels()
        self.check(plain, NOT_EVALUABLE, 'missing_error_bar_geometry', valueRaw='50', errorMarginRaw='5', barLabel='A')

    def test_07b_error_bar_details(self):
        upper_only = Chart().y_axis(PERCENT).bar(130, 200, 300, 'A').whisker(145, 190, 200).panels()
        self.assertIsNone(self.bar_values(upper_only[0], 'A')['lowerErr'])
        self.check(upper_only, CONSISTENT, valueRaw='50', errorMarginRaw='5%', barLabel='A')
        self.check(upper_only, PROVEN, valueRaw='50%', errorMarginRaw='15', barLabel='A')
        grid = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A')
        grid.page.draw_line((145, 98), (145, 300), width=.5)
        self.check(grid.panels(), NOT_EVALUABLE, 'missing_error_bar_geometry',
                   valueRaw='50', errorMarginRaw='15', barLabel='A')
        point = Chart().y_axis(LINEAR).x_axis({100: '0', 200: '10', 300: '20'}).whisker(200, 170, 190)
        point.page.draw_circle((200, 180), 3, fill=BLUE, color=None)
        self.check(point.panels(), CONSISTENT, valueRaw='60', errorMarginRaw='5', xValue='10')
        self.check(point.panels(), PROVEN, valueRaw='60', errorMarginRaw='15', xValue='10')

    RISE = [(100, 280), (150, 240), (200, 220), (250, 180), (300, 160)]
    FALL = [(100, 120), (150, 130), (200, 135), (250, 140), (300, 145)]

    def lines(self, *curves):
        chart = Chart().y_axis(LINEAR).x_axis({100: '0', 200: '10', 300: '20'})
        for points, color in curves:
            chart.curve(points, color)
        return chart

    def test_08_occluded_curves(self):
        claim = dict(valueRaw='40', xValue='10')
        self.check(self.lines((self.RISE, BLUE)).panels(), CONSISTENT, **claim)

        def cover(chart):
            chart.page.draw_rect((180, 200, 220, 240), fill=(1, 1, 1), color=None)

        def clipped():
            chart = Chart()
            doc, xref = chart.doc, chart.doc.get_new_xref()
            doc.update_object(xref, '<<>>')
            doc.update_stream(xref, b'q 100 150 200 150 re W n 0 0 1 RG 100 120 m 200 180 l 300 240 l S Q')
            chart.y_axis(LINEAR).x_axis({100: '0', 200: '10', 300: '20'})
            chart.page.clean_contents()
            content = chart.page.get_contents()[0]
            doc.update_stream(content, doc.xref_stream(content) + b'\n' + doc.xref_stream(xref))
            return chart
        covered, imaged = self.lines((self.RISE, BLUE)), self.lines((self.RISE, BLUE)).image((180, 200, 220, 240))
        cover(covered)
        crossing = self.lines((self.RISE, BLUE), ([(x, 380 - y) for x, y in self.RISE], RED)).legend(
            ('Ours', BLUE), ('Base', RED), line=True)
        overlap = self.lines((self.RISE, BLUE), (self.RISE[1:4], RED)).legend(('Ours', BLUE), ('Base', RED), line=True)
        for name, chart, series in (('fill', covered, None), ('image', imaged, None), ('clip', clipped(), None),
                                    ('crossing', crossing, 'Ours'), ('overlap', overlap, 'Ours')):
            with self.subTest(name):
                self.check(chart.panels(), NOT_EVALUABLE, 'occluded_curve', seriesLabel=series, **claim)
        behind = Chart()
        cover(behind)
        behind.y_axis(LINEAR).x_axis({100: '0', 200: '10', 300: '20'}).curve(self.RISE, BLUE)
        self.check(behind.panels(), CONSISTENT, **claim)

    def test_08b_covered_bar(self):
        chart = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').bar(210, 160, 300, 'B')
        chart.page.draw_rect((125, 190, 165, 220), fill=(1, 1, 1), color=None)
        self.check(chart.panels(), NOT_EVALUABLE, 'occluded_curve', valueRaw='90', barLabel='A')
        self.check(chart.panels(), CONSISTENT, valueRaw='70', barLabel='B')

    def test_09_other_series_never_excuses_the_named_one(self):
        panels = self.lines((self.RISE, BLUE), (self.FALL, RED)).legend(
            ('Ours', BLUE), ('Base', RED), line=True).panels()
        self.check(panels, CONSISTENT, valueRaw='82', xValue='10', seriesLabel='Base')
        self.check(panels, PROVEN, valueRaw='82', xValue='10', seriesLabel='Ours')
        self.check(panels, CONSISTENT, valueRaw='70', metricKind='max', seriesLabel='ours')
        self.check(panels, PROVEN, valueRaw='90', metricKind='max', seriesLabel='Ours')
        self.check(panels, CONSISTENT, valueRaw='10', metricKind='min', seriesLabel='Ours')
        self.check(panels, NOT_EVALUABLE, 'unmatched_series', valueRaw='82', xValue='10', seriesLabel='Other')
        self.check(panels, NOT_EVALUABLE, 'ambiguous_series', valueRaw='82', xValue='10')
        self.check(panels, NOT_EVALUABLE, 'missing_x_value', valueRaw='82', seriesLabel='Ours')
        self.check(panels, NOT_EVALUABLE, 'x_between_points', valueRaw='82', xValue='7', seriesLabel='Ours')
        self.check(panels, NOT_EVALUABLE, 'unmatched_panel', valueRaw='82', panelId='2')
        same = self.lines((self.RISE, BLUE), (self.FALL, BLUE)).legend(('Ours', BLUE), line=True).panels()
        self.check(same, NOT_EVALUABLE, 'ambiguous_series', valueRaw='82', xValue='10', seriesLabel='Ours')

    def test_09b_curve_drawn_as_separate_segments(self):
        chart = self.lines()
        for a, b in zip(self.RISE, self.RISE[1:]):
            chart.page.draw_line(a, b, color=BLUE, width=1)
        self.check(chart.panels(), CONSISTENT, valueRaw='60', xValue='15')
        self.check(chart.panels(), PROVEN, valueRaw='70', xValue='15')

    def test_10_raster_and_hybrid_figures(self):
        raster = Chart().image((60, 60, 340, 320)).panels()
        hybrid = Chart().y_axis(LINEAR).x_axis({100: '0', 200: '10', 300: '20'}).legend(('Ours', BLUE), ('Base', RED))
        for name, panels in (('raster', raster), ('hybrid', hybrid.image((101, 100, 299, 299)).panels())):
            with self.subTest(name):
                self.check(panels, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='82', seriesLabel='Ours')
        self.check([], NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='82')

    def test_11_contradictory_ticks(self):
        panels = Chart().y_axis({100: '100', 150: '75', 203: '50', 300: '0'}).bar(130, 200, 300, 'A').panels()
        self.check(panels, NOT_EVALUABLE, 'axis_inconsistent', valueRaw='90', barLabel='A')

    NUMERIC = {100: '0', 200: '10', 300: '20'}

    def test_12_split_axes_and_frames_are_not_curves(self):
        paths = dict(spine=[(100, 300), (200, 300), (300, 300)], ell=[(100, 100), (100, 300), (200, 300), (300, 300)],
                     frame=[(100, 300), (200, 300), (300, 300), (300, 200), (300, 100), (200, 100), (100, 100), (100, 300)])
        for name, path in paths.items():
            for legend, separate in itertools.product(((), (('Ours', (0, 0, 0)),)), (True, False)):
                with self.subTest(name, legend=legend, separate=separate):
                    chart = Chart().y_axis(LINEAR).x_axis(self.NUMERIC).legend(*legend, line=True)
                    for part in zip(path, path[1:]) if separate else [path]:
                        chart.curve(part, (0, 0, 0))
                    chart.image((101, 100, 299, 299))
                    self.check(chart.panels(), NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='80', xValue='10',
                               seriesLabel=legend[0][0] if legend else None)
        step = [(100, 250), (200, 250), (200, 200), (300, 200)]
        self.check(self.lines((step, BLUE)).panels(), CONSISTENT, valueRaw='50', xValue='20')

    def test_12b_transparent_marks_are_ignored(self):
        claim = dict(valueRaw='80', xValue='10')
        for opacity, verdict, reason in ((0, NOT_EVALUABLE, 'no_native_vector_geometry'), (.5, PROVEN, None)):
            with self.subTest(opacity=opacity):
                point = self.lines()
                point.page.draw_circle((200, 200), 3, fill=BLUE, color=None, fill_opacity=opacity)
                self.check(point.panels(), verdict, reason, **claim)
                line = self.lines()
                line.curve(self.RISE, BLUE, stroke_opacity=opacity)
                self.check(line.panels(), verdict, reason, **claim)

    def test_13_same_color_fill_covers_a_curve(self):
        chart = self.lines((self.RISE, BLUE))
        chart.page.draw_rect((180, 200, 220, 240), fill=BLUE, color=None)
        self.check(chart.panels(), NOT_EVALUABLE, 'occluded_curve', valueRaw='80', xValue='10')
        marked = self.lines((self.RISE, BLUE))
        for vertex in self.RISE:   # the curve's own markers show its vertices
            marked.page.draw_circle(vertex, 3, fill=BLUE, color=None)
        self.check(marked.panels(), CONSISTENT, valueRaw='40', xValue='10')
        self.check(marked.panels(), PROVEN, valueRaw='80', xValue='10')
        marked.page.draw_circle((190, 224), 3, fill=BLUE, color=None)
        self.check(marked.panels(), NOT_EVALUABLE, 'occluded_curve', valueRaw='80', xValue='10')

    def test_13b_horizontal_series_in_the_legend(self):
        def chart(y, *middle):
            return self.lines((self.RISE, BLUE), ([(100, y), *middle, (300, y)], RED)).legend(
                ('Ours', BLUE), ('Base', RED), line=True)
        for name, flat in (('one segment', chart(220)), ('two segments', chart(230, (200, 230))), ('at 50', chart(200))):
            with self.subTest(name):
                self.check(flat.panels(), NOT_EVALUABLE, 'occluded_curve',
                           valueRaw='80', xValue='10', seriesLabel='Ours')
        apart = chart(130, (200, 130)).panels()
        self.check(apart, PROVEN, valueRaw='80', xValue='10', seriesLabel='Ours')
        self.check(apart, CONSISTENT, valueRaw='85', xValue='10', seriesLabel='Base')
        grid = self.lines((self.RISE, BLUE)).legend(('Ours', BLUE), ('Base', (0, 0, 0)), line=True)
        for y in LINEAR:
            grid.page.draw_line((100, y), (300, y), width=.5)
        self.check(grid.panels(), CONSISTENT, valueRaw='40', xValue='10', seriesLabel='Ours')
        self.check(grid.panels(), NOT_EVALUABLE, 'unmatched_series', valueRaw='80', xValue='10', seriesLabel='Base')

    def test_13c_dashed_grid_line_is_not_the_solid_legend_series(self):
        claim = dict(valueRaw='80', xValue='10')
        for line, y in itertools.product((True, False), (200, 230)):   # a stroke or a patch in the legend
            if not line and y == 230:
                continue   # a patch shows no dash state, so a dashed line off the ticks can be its series
            with self.subTest(line=line, y=y):
                chart = self.lines().legend(('Ours', BLACK), line=line).image((101, 100, 299, 299))
                chart.page.draw_line((100, y), (300, y), width=.5, dashes='[3 3] 0')
                self.check(chart.panels(), NOT_EVALUABLE, 'no_native_vector_geometry', seriesLabel='Ours', **claim)
                self.check(chart.panels(), NOT_EVALUABLE, 'no_native_vector_geometry', **claim)
        grid = self.lines((self.RISE, BLUE)).legend(('Ours', BLUE), ('Base', BLACK), line=True)
        for y in (150, 200, 250):
            grid.page.draw_line((100, y), (300, y), width=.5, dashes='[3 3] 0')
        self.check(grid.panels(), CONSISTENT, valueRaw='40', xValue='10', seriesLabel='Ours')
        dashed = self.lines()
        for a, b, y in ((230, 245, 60), (100, 300, 200)):   # the legend shows this dash pattern
            dashed.page.draw_line((a, y), (b, y), width=1, dashes='[3 3] 0')
        dashed.page.insert_text((250, 63), 'Base', fontsize=8)
        self.check(dashed.panels(), CONSISTENT, valueRaw='50', xValue='0', seriesLabel='Base')
        self.check(dashed.panels(), PROVEN, valueRaw='80', xValue='0', seriesLabel='Base')

    def test_13d_black_series_among_black_axes(self):
        for name, frame, width in (('axes', False, 1), ('axis width', False, .8), ('frame', True, .8)):
            with self.subTest(name):
                chart = self.lines((self.RISE, BLUE)).legend(('Ours', BLUE), ('Base', BLACK), line=True)
                if frame:
                    chart.page.draw_line((100, 100), (300, 100), width=.8)
                    chart.page.draw_line((300, 100), (300, 300), width=.8)
                chart.page.draw_line((100, 200), (300, 200), color=BLACK, width=width)
                for value in ('80', '40'):
                    self.check(chart.panels(), NOT_EVALUABLE, 'occluded_curve',
                               valueRaw=value, xValue='10', seriesLabel='Ours')
        # Over raster data the same line may be the only grid line, so it never contradicts a claim itself.
        hybrid = self.lines().legend(('Ours', BLACK), line=True).image((101, 100, 299, 299))
        hybrid.page.draw_line((100, 200), (300, 200), width=.5)
        for series in ('Ours', None):
            self.check(hybrid.panels(), NOT_EVALUABLE, 'ambiguous_series', valueRaw='80', xValue='0', seriesLabel=series)

    def test_13e_grid_line_in_the_legend_paint_decides_no_claim(self):
        gray = (.6, .6, .6)
        cases = [('grid cross', None, True), ('horizontal only', None, False), ('dashed cross', '[3 3] 0', True)]
        for name, dashes, vertical in cases:
            chart = self.lines().image((101, 100, 299, 299))
            for a, b in [((230, 60), (245, 60)), ((100, 200), (300, 200))] + [((200, 100), (200, 300))] * vertical:
                chart.page.draw_line(a, b, color=gray, width=.5, dashes=dashes)
            chart.page.insert_text((250, 63), 'Ours', fontsize=8)
            for claim in (dict(xValue='0'), dict(metricKind='max'), dict(metricKind='min')):
                with self.subTest(name, **claim):
                    self.check(chart.panels(), NOT_EVALUABLE, 'ambiguous_series',
                               seriesLabel='Ours', valueRaw='80', **claim)
        for color in (BLACK, RED, gray):   # the same line still hides the curve that it crosses
            with self.subTest(color=color):
                crossed = self.lines((self.RISE, BLUE), ([(100, 200), (300, 200)], color)).legend(
                    ('Ours', BLUE), ('Base', color), line=True)
                self.check(crossed.panels(), NOT_EVALUABLE, 'occluded_curve',
                           valueRaw='80', xValue='10', seriesLabel='Ours')

    def test_14_numeric_x_binds_by_position(self):
        def points(*centers):
            chart = self.lines().legend(('Ours', BLUE), ('Base', RED))
            for x, color in centers:
                chart.page.draw_circle((x, 150), 3, fill=color, color=None)
            return chart.panels()
        claim = dict(seriesLabel='Ours', valueRaw='60')
        for name, panels in (('two series', points((180, BLUE), (220, RED))), ('one', points((180, BLUE), (220, BLUE)))):
            with self.subTest(name):
                self.check(panels, NOT_EVALUABLE, 'x_between_points', xValue='10', **claim)
                self.check(panels, NOT_EVALUABLE, 'unmatched_series', barLabel='10', **claim)
                self.check(panels, PROVEN, xValue='8', **claim)
        exact = points((180, BLUE), (200, BLUE), (220, BLUE))
        self.check(exact, PROVEN, xValue='10', **claim)
        self.check(exact, CONSISTENT, xValue='10', seriesLabel='Ours', valueRaw='75')
        curve = self.lines(([(100, 280), (180, 150), (220, 150), (300, 100)], BLUE)).panels()
        self.check(curve, NOT_EVALUABLE, 'x_between_points', xValue='10', valueRaw='60')
        near = self.lines(([(100, 280), (198.5, 150), (300, 100)], BLUE)).panels()
        self.check(near, NOT_EVALUABLE, 'x_between_points', xValue='10', valueRaw='60')

    def test_14b_numeric_x_and_bars(self):
        def bars(*columns):
            chart = self.lines().legend(('Ours', BLUE), ('Base', RED))
            for x, color in columns:
                chart.bar(x, 150, 300, color=color)
            return chart.panels()
        apart = bars((165, BLUE), (205, RED))
        self.check(apart, NOT_EVALUABLE, 'x_between_points', xValue='10', valueRaw='60', seriesLabel='Ours')
        self.check(apart, NOT_EVALUABLE, 'x_between_points', xValue='10', valueRaw='60')
        self.check(apart, PROVEN, barLabel='10', valueRaw='60', seriesLabel='Ours')
        single = bars((185, BLUE))
        self.check(single, PROVEN, xValue='10', valueRaw='60')
        self.check(single, CONSISTENT, xValue='10', valueRaw='75')
        self.check(single, CONSISTENT, xValue='10', barLabel='10', valueRaw='75')
        for value, label in itertools.product(('9', '11'), (None, '10')):
            with self.subTest(xValue=value, barLabel=label):
                self.check(single, NOT_EVALUABLE, 'x_between_points', xValue=value, barLabel=label, valueRaw='60')

    def test_15_shared_baseline_beats_a_bar_top(self):
        ticks = {100: '100', 180: '50', 260: '0'}
        for drop, lines in ((7, True), (-1, True), (7, False)):
            with self.subTest(drop=drop, lines=lines):
                chart = Chart().y_axis(ticks, drop=drop, lines=lines)
                chart.page.insert_text((142, 276), 'A', fontsize=8)
                chart.page.insert_text((222, 276), 'B', fontsize=8)
                panels = chart.bar(130, 180, 260).bar(210, 100, 260).panels()
                self.assertEqual({m['base'] for m in panels[0]['marks']}, {260})
                self.assertEqual(len(panels[0]['marks']), 2)
                self.check(panels, CONSISTENT, valueRaw='50', barLabel='A')
                self.check(panels, CONSISTENT, valueRaw='100', barLabel='B')
                self.check(panels, PROVEN, valueRaw='20', barLabel='B')
        single = Chart().y_axis(ticks, drop=7).bar(210, 100, 260).panels()
        self.check(single, CONSISTENT, valueRaw='100')
        boxes = Chart().y_axis(LINEAR).bar(130, 150, 220, 'A').bar(210, 98, 220, 'B').panels()
        self.check(boxes, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='90', barLabel='B')

    def test_15b_drawn_baseline_at_a_nonzero_value(self):
        def chart(*lines, drop=7, bottom=260):
            out = Chart().y_axis(LINEAR, drop=drop).bar(130, 180, bottom, 'A').bar(210, 100, bottom, 'B')
            for y, end in lines:
                out.page.draw_line((100, y), (end, y), width=.5)
            return out.panels()
        for drop in (3, 7, -1):
            with self.subTest(drop=drop):
                panels = chart((260, 300), drop=drop)   # y=260 is 20 on this axis
                self.assertEqual([(m['label'], m['base']) for m in panels[0]['marks']], [('A', 260), ('B', 260)])
                self.check(panels, CONSISTENT, valueRaw='60', barLabel='A')
                self.check(panels, CONSISTENT, valueRaw='100', barLabel='B')
                self.check(panels, PROVEN, valueRaw='20', barLabel='B')
        grid = [(y, 300) for y in LINEAR]
        for name, panels in (('no line', chart()), ('line under one box', chart((260, 170))),
                             ('line elsewhere', chart((240, 300))), ('tick grid', chart(*grid, bottom=200))):
            with self.subTest(name):
                self.check(panels, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='20', barLabel='B')

    def test_15c_minor_grid_line_is_not_a_drawn_baseline(self):
        def chart(ys, bottom):
            out = Chart().y_axis(LINEAR)
            for y in ys:
                out.page.draw_line((100, y), (300, y), width=.5, dashes='[3 3] 0')
            return out.bar(130, 150, bottom, 'A').bar(210, 170, bottom, 'B').panels()
        minor = range(100, 301, 20)
        for name, ys in (('every line', minor), ('any draw order', [*minor[::2], *minor[1::2]]),
                         ('ticks drawn apart', [y for y in minor if y not in LINEAR]),
                         ('uneven rounding', [y + .3 * (y % 40 == 0) for y in minor])):
            with self.subTest(name):
                self.check(chart(ys, 220), NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='90', barLabel='A')
        # A baseline in the paint of the grid breaks its spacing, so it is still a baseline.
        for name, ys, bottom in (('alone', [260], 260), ('among tick lines', [*LINEAR, 260], 260),
                                 ('among minor lines', [*range(100, 300, 40), 240], 240)):
            with self.subTest(name):
                panels = chart(ys, bottom)
                self.check(panels, CONSISTENT, valueRaw='75', barLabel='A')
                self.check(panels, PROVEN, valueRaw='90', barLabel='A')

    def test_15d_minor_grid_in_another_style_than_the_major_grid(self):
        ticks, minor = {120: '90', 180: '60', 240: '30', 300: '0'}, (140, 160, 200, 220, 260, 280)
        dual = {100: '8', 150: '6', 200: '4', 300: '0'}

        def chart(axis, solid, dashed, *boxes, right=None, **style):
            out = Chart().y_axis(axis, **style)
            if right:
                out.y_axis(right, side='right')
            for ys, dashes in ((solid, None), (dashed, '[3 3] 0')):
                for y in ys:
                    out.page.draw_line((100, y), (300, y), width=.5, color=(.6, .6, .6), dashes=dashes)
            for x, (top, bottom), label in zip((130, 210), boxes, 'AB'):
                out.bar(x, top, bottom, label)
            return out.panels()
        floating = (150, 220), (170, 220)
        for name, panels in (
                ('solid major, dashed minor', chart(ticks, ticks, minor, *floating)),
                ('ticks known by offset labels', chart(ticks, ticks, minor, *floating, lines=False, drop=7)),
                ('second axis', chart(ticks, ticks, minor, *floating, right=dual)),
                ('minor lines only', chart(ticks, (), minor, *floating)),
                ('one minor line per tick gap', chart(LINEAR, (), (150, 250), (180, 250), (200, 250)))):
            with self.subTest(name):
                self.check(panels, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='90', barLabel='A')
        # A right tick on the line, or the right origin on its neighbor, says nothing about the grid of the left axis.
        for name, panels in (
                ('right tick', chart(ticks, ticks, minor, *floating, right={150: '10', 220: '5', 290: '0'})),
                ('right tick, labels only', chart(ticks, ticks, minor, *floating, lines=False, drop=7,
                                                  right={150: '10', 220: '5', 290: '0'})),
                ('right origin', chart(LINEAR, (), (150, 250), (120, 150), (130, 150),
                                       right={130: '10', 190: '5', 250: '0'}))):
            with self.subTest(name):
                self.check(panels, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='70', barLabel='A',
                           axisSide='left')
        # Evenly spaced ticks make no grid of a baseline on a tick, nor of one that breaks the minor spacing.
        for name, panels, right_value in (
                ('on a tick, second line apart', chart(LINEAR, (), (200, 150), (130, 200), (170, 200)), '85'),
                ('between minor lines', chart(ticks, ticks, (*minor, 230), (150, 230), (170, 230)), '75')):
            with self.subTest(name):
                self.check(panels, CONSISTENT, valueRaw=right_value, barLabel='A')
                self.check(panels, PROVEN, valueRaw='95', barLabel='A')

    def test_15e_two_dashed_legend_lines_stay_series(self):
        chart = self.lines((self.RISE, BLUE)).legend(('Ours', BLUE), line=True)
        chart.page.draw_line((230, 72), (245, 72), width=1, dashes='[3 3] 0')
        chart.page.insert_text((250, 75), 'Base', fontsize=8)
        for y in (150, 250):
            chart.page.draw_line((100, y), (300, y), width=1, dashes='[3 3] 0')
        self.check(chart.panels(), NOT_EVALUABLE, 'ambiguous_series', valueRaw='75', xValue='10')

    def test_15f_minor_grid_does_not_depend_on_the_label_offset(self):
        def chart(drop, minor, bottom, *reference):
            out = Chart().y_axis(LINEAR, lines=False, drop=drop)
            for y in minor:
                out.page.draw_line((100, y), (300, y), width=.5, dashes='[3 3] 0')
            for y in reference:
                out.page.draw_line((100, y), (300, y), width=.5, color=RED)
            return out.bar(130, 180, bottom, 'A').bar(210, 200, bottom, 'B').panels()
        for drop in range(9):
            for name, panels in (('one line per tick gap', chart(drop, (150, 250), 250)),
                                 ('three lines per tick gap', chart(drop, (125, 150, 175, 225, 250, 275), 250)),
                                 ('another line beside a tick', chart(drop, (150, 250), 250, 203))):
                with self.subTest(name, drop=drop):
                    self.check(panels, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='90', barLabel='A')
            for name, panels in (('baseline alone', chart(drop, (250,), 250)),
                                 ('baseline off the spacing', chart(drop, (150, 230), 230)),
                                 ('baseline among tick lines', chart(drop, (*LINEAR, 260), 260))):
                with self.subTest(name, drop=drop):
                    self.check(panels, CONSISTENT, valueRaw='60', barLabel='A')
                    self.check(panels, PROVEN, valueRaw='90', barLabel='A')

    def test_15g_log_minor_line_drawn_dash_by_dash(self):
        def chart(ticks, y, dashes):
            out = Chart().y_axis(ticks)
            for a, b in dashes:
                out.page.draw_line((a, y), (b, y), width=.5)
            return out.bar(130, 150, y, 'A').bar(210, 170, y, 'B').panels()
        inner, minor = {120: '1000', 180: '100', 240: '10'}, 281.9382   # the minor line of 2, below the last tick
        separate, wide = ([(x, x + 6) for x in range(100, 300, pitch)] for pitch in (10, 20))
        whole = Chart().y_axis(inner)
        whole.page.draw_line((100, minor), (300, minor), width=.5, dashes='[6 4] 0')
        for name, panels in (('one dashed line', whole.bar(130, 150, minor, 'A').bar(210, 170, minor, 'B').panels()),
                             ('separate dashes', chart(inner, minor, separate)),
                             ('any draw order', chart(inner, minor, separate[::2] + separate[1::2])),
                             ('dots', chart(inner, minor, [(x, x + 1) for x in range(100, 300, 3)])),
                             ('under one bar', chart(inner, minor, separate[:6])),
                             ('gaps of 14', chart(inner, minor, wide)),
                             ('gaps of 14, any draw order', chart(inner, minor, wide[::2] + wide[1::2])),
                             ('gaps of 14, drawn twice', chart(inner, minor, wide * 2)),
                             ('gaps of 24', chart(inner, minor, [(x, x + 4) for x in range(100, 300, 28)])),
                             ('gaps of 4 and 24', chart(inner, minor, [(x + d, x + d + 6) for x in range(100, 300, 40) for d in (0, 10)]))):
            with self.subTest(name):
                self.check(panels, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='30', barLabel='A')
        # A baseline on a decade stays one, and tick marks on two sides of the plot are no line.
        decades = {120: '1000', 180: '100', 240: '10', 300: '1'}
        for name, panels in (('dashed baseline', chart(decades, 300, separate)),
                             ('dashed baseline, gaps of 14', chart(decades, 300, wide)),
                             ('ticks of two axes', chart(decades, 300, [(95, 100), (300, 305)]))):
            with self.subTest(name):
                self.check(panels, PROVEN, valueRaw='30', barLabel='A')
                self.check(panels, CONSISTENT, valueRaw='316', barLabel='A')
        for ends in ([(95, 100), (300, 305)], [(95, 100), (142, 148), (300, 305)]):   # the second with an error bar cap
            flat = [dict(points=[(a, 200), (b, 200)], half=.25) for a, b in ends]
            self.assertEqual([bounds._ends(run) for run in bounds._dash_runs(flat)], ends)

    def test_16_value_and_error_units_are_independent(self):
        share, percent, plain = (Chart().y_axis(ticks).bar(130, 200, 300, 'A').whisker(145, 190, 210).panels()
                                 for ticks in ({100: '1.0', 200: '0.5', 300: '0.0'}, PERCENT, LINEAR))
        cases = [(share, '0.50', '5%', CONSISTENT), (share, '0.50', '20%', PROVEN), (share, '50%', '0.05', CONSISTENT),
                 (share, '50%', '0.20', PROVEN), (share, '50%', '5', None), (share, '0.50', '5', None),
                 (percent, '50', '5%', CONSISTENT), (percent, '50%', '15', PROVEN), (percent, '50', '0.8', PROVEN),
                 (percent, '50%', '0.05', None), (percent, '0.50', '5%', None),
                 (plain, '50', '5%', None), (plain, '50%', '5', None)]
        for panels, value, margin, verdict in cases:
            with self.subTest(value=value, margin=margin):
                self.check(panels, verdict or NOT_EVALUABLE, None if verdict else 'unit_mismatch',
                           valueRaw=value, errorMarginRaw=margin, barLabel='A')

    def test_17_error_bar_type_from_text(self):
        spec = bounds.parse_error_bar_spec
        cases = {'95% CI': 'CI:95', '99% confidence interval': 'CI:99', 'CI (90%)': 'CI:90', 'Error bars: CI': 'CI:unspecified',
                 '±1 SD': 'SD:1', 'mean ± 2 SD': 'SD:2', 'two standard deviations': 'SD:2', '50 ± 5 SD': 'SD:1',
                 '50% ± 5% SD': 'SD:1', '50 mg ± 5 SD': 'SD:1', '50 (SD 5)': 'SD:1', 'mean ± s.e.m.': 'SE:1', 'twice the SEM': 'SE:2',
                 'standard errors of the mean': 'SE:1', 'Whiskers show the IQR': 'INTERVAL_NON_SYMMETRIC',
                 'min-max': 'INTERVAL_NON_SYMMETRIC', 'Error bars show the range': 'INTERVAL_NON_SYMMETRIC',
                 'Bars show SD, whiskers 95% CI': 'ambiguous', 'Dose range of the drug': None, '': None}
        for text, code in cases.items():
            with self.subTest(text):
                self.assertEqual(spec(text), code)
        lettered = 'Figure 1. (a) Growth, mean ± SD. (b) Rates, 95% CI.'
        self.assertEqual([spec(lettered, panel_letter=x) for x in (None, 'A', 'b')], ['ambiguous', 'SD:1', 'CI:95'])
        listed = 'Fig. 1A and 1B. Error bars: A, SD; B, SEM.'
        self.assertEqual([spec(listed, panel_letter=x) for x in 'AB'], ['SD:1', 'SE:1'])
        # A type named under b alone may not hold for a.
        self.assertEqual(spec('Figure 1. (a) Growth. (b) Rates, mean ± SD.', panel_letter='a'), 'ambiguous')
        for caption, codes in (('Fig. 1A and 1B. (B) Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. (B) Time (s), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1B and 1C. (C) Mean ± SD.', ['ambiguous', 'ambiguous', 'SD:1']),
                               ('Fig. 1. (B) Mean ± SD. (C) Rates.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. Growth. (B) Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. Mean ± SD. (B) Growth. (C) Rates.', ['SD:1', 'SD:1', 'SD:1']),
                               ('Fig. 1A and 1B. Mean ± SD.', ['SD:1', 'SD:1', 'SD:1']),
                               ('Fig. 1(a), (b), and (c). Mean ± SD.', ['SD:1', 'SD:1', 'SD:1']),
                               ('Figure 1 (A, B) Mean ± SD. (C) Rates, 95% CI.', ['SD:1', 'SD:1', 'CI:95']),
                               ('Fig. 1. (A) Growth. (C) Mean ± SD.', ['ambiguous', 'ambiguous', 'SD:1']),
                               ('Fig. 1. A, Growth. C, Mean ± SD.', ['ambiguous', 'ambiguous', 'SD:1']),
                               ('Fig. 1A. Growth. Fig. 1B. Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A. Mean ± SD. Fig. 1B. Growth.', ['SD:1', 'ambiguous', 'ambiguous']),
                               ('Fig. 1A and 1B. (B) Current (A), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth and rates (B), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. Growth (A) and rates (B), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) As in Fig. 1A, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) As in Fig. 2A, mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. (A) Growth. (B) As in (A), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. Rates, SD in (A), SEM in (C).', ['ambiguous'] * 3),
                               ('Fig. 1. Rates, SD in (A), SEM in (B).', ['ambiguous'] * 3),
                               ('Fig. 1. Panel A, growth. Panel B, mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. (A) Growth\n(B) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. Growth\n(B) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth (B) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth\n(C) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A, Growth\nB, Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A, Growth.\nB, Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. A, Growth.\u00a0B, Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. A, Growth.\u2009B, Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. (A) Growth. (B) Cf. A, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Compare vs. A, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) As in\nA, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) As in\npanel A, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Compared to panel (A), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Mean ± SD in panel A.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Mean ± SD (A).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Mean ± SD (panel A).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Mean ± SD (Fig. 1A).', ['ambiguous'] * 3),
                               ('Fig. 1. Panel A shows growth. Panel B shows mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. Panel A. Growth. Panel B. n = 10, mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. (A) Growth. B. n = 10, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. B. mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Group A. B, Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Group A. B. Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Control. (B) Bees. A. mellifera wing length, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Control. (B) Fish. D. rerio length, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Control. (B) J. A. Smith, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Control. A. J. Smith reported mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Control. A. Smith reported mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1D. (A) Group S. D. Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A: Growth at 8 a.m. B: Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. (A) Growth. ( B ) Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. A: Growth. B:Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. A, Growth. B,Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. (A) Growth. B.Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. B.mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. B.n = 10, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A: Growth, B: Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A: Growth – B: Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A: Growth - B: Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A - Growth. B - Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. A - Growth. B- Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. A: Growth. B-Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A: Growth and B: Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A, Growth and B, Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A) Growth and B) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A) Growth & B) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A, Growth/B, Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A) Growth B) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A: Growth / B: Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A: Growth B: Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. Error bars in B represent SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. A shows growth, whereas B shows mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (a) Growth. (b) Error bars in a represent SD.', ['ambiguous'] * 3),
                               ('Fig. 1a and 1b. Mean ± SD in a only.', ['ambiguous'] * 3),
                               ('Fig. 1a and 1b. (b) Growth. Error bars in a denote SD.', ['ambiguous'] * 3),
                               ('Fig. 1a and 1b. (b) Growth. Error bars in a reflect SD.', ['ambiguous'] * 3),
                               ('Fig. 1a and 1b. (b) Growth. Error bars in a correspond to SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth. A error bars represent SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth. A estimates are shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth. A measurements are shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth. A observations are shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth. A log values are shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth. A linear fits are shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. B ≈ 70 ± 5 SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. B ≈ 70 ± 5 SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F ≈ 70% ± 5% SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F ≈ 70 kg ± 5 kg SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F ≈ 70 (± 5 SD).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70 (standard deviation 5).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70 (s.d. 5).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, SD = 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, SD = .5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, SD = (.1).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, SD approximately .1.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, (SD = .1).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, with SD = .1.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, SD ≤ .1.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, SD equals .1.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, 95% CI from .5 to .9.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, SD = 5 cells.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, SD = 5 patients.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, n = 1,000, median = 68, mode = 65, SD = 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, n = 1,000, approx. SD = 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, n = 1,000, Approx. Standard deviation = 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, n = 10, SD = .1.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, (n = 10, SD = .1).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = .7, SD = .1 (mean ± SD).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, SD of 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70, standard deviation of 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. P ≈ 70, SD ≈ 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. P ≈ −0.5, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70 (n = 10 (controls), SD 5).', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F = 70 (n = 10), SD = 5.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F ≈ 70 kg (SD 5).', ['ambiguous'] * 3),
                               ('Fig. 1A. Group B results are shown as mean ± SD.', ['SD:1', 'SD:1', 'SD:1']),
                               ('Fig. 1. (A) Growth. F ≈ 70 [SD 5].', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. F ≈ 1,000 ± 5 SD.', ['ambiguous'] * 3),
                               ('Fig. 1. A raw data (mean ± SD). Fig. 1B. Growth.', ['ambiguous'] * 3),
                               ('Fig. 1. A baseline data (mean ± SD). Fig. 1B. Growth.', ['ambiguous'] * 3),
                               ('Fig. 1a and 1b. (b) Growth. a estimates are shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth. Error bars in a show SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (a) Mean ± SD in b only. (b) Growth.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. Mean ± SD in b only.', ['ambiguous'] * 3),
                               ('Fig. 1. (a) Growth. (b) Mean ± SD in a sample of 5.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. (A) Growth. (B) Mean ± SD in a report of 5 runs.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. (A) Growth. (B) Mean ± SD in a study of 20 patients.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. (B) Growth. A plot of growth, mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. a shows growth, whereas b shows mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. B error bars represent SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. (B) Mean ± SD in a sample of 5.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. (B) Growth. A total of 5 runs, mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. A total of 5 runs, mean ± SD.', ['SD:1', 'SD:1', 'SD:1']),
                               ('Fig. 1A and 1B. (A) Growth(B) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth( B ) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. [B] Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. A – Growth. B – Mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. (A) Growth. (B) Data, e.g. from 5 runs, mean ± SD.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1. (A) Growth. (B) Subgroups: a, mean ± SD; b, high.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Subgroups: (a) mean ± SD; (b) high.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Note: (A) is baseline; mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Ratio: Fig. 1A shows baseline, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth. (B) Mean ± s.d. of 5 runs.', ['ambiguous', 'SD:1', 'ambiguous']),
                               ('Fig. 1A and 1B. Mean ± s. d. of 5 runs.', ['SD:1', 'SD:1', 'SD:1']),
                               ('Fig. 1. (A) Growth. (B) As in\nFig. 1A, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) As in\nFig. 1A. Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Current\n(A), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Current\n(A) was 50, mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Current\n(A) versus voltage (V), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Current\n(A) – voltage (V), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) See also\nFig. 1A. Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1C. (A) Growth\n(C) is shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1C. (A) Growth\n(c) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth\n(D) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth\n(C) Mean ± SD. See Fig. 2A.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth\n(C) is shown as mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth\n(A) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (B) Growth\n(A) – Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (a) Growth. (b) Current\n(A): mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (a) Growth. (b) Current at day 5\n(A): mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (a) Growth. (b) Current (see ref. 5)\n(A): mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. Response\n(A) Growth\n(C) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. Mean ± SD unless otherwise noted\n(B) shows mean ± SEM.', ['ambiguous'] * 3),
                               ('Fig. 1B. Current\n(A): mean ± SD. Fig. 1A. Growth.', ['ambiguous'] * 3),
                               ('Fig. 1A. Magnetic field\n(B): mean ± SD. Fig. 1B. Growth.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1C. (A) Growth at day 5 (C) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1C. (A) Growth at day 5 (C), Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1C. Growth at day 5 (C) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1C. (A) Charge (C): mean ± SD. Panel C shows time.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth at day 5 (C) Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (a) Growth. (b) Current at day 5 (A): mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. Response\n(A) Growth\n(C), Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. Response\n(A), growth\n(C), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Charge\n(C): mean ± SD. (C) Time.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Growth. (B) Charge\n(C): mean ± SD\n(C) Time.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Growth\nFig. 1B. Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) The dashed line matches\nFig. 1B. Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Time\n(s) was measured, mean ± SD. (B) Growth.', ['ambiguous'] * 3),
                               ('Fig. 1. (A) Potential\n(V) was measured, mean ± SD. (B) Growth.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. (A) Potential\n(V) versus current (A), mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A. Growth\nFig. 1B. Mean ± SD.', ['ambiguous'] * 3),
                               ('Fig. 1A and 1B. E. coli growth, mean ± s.d. of 5 runs.', ['ambiguous'] * 3)):
            with self.subTest(caption):
                self.assertEqual([spec(caption, panel_letter=x) for x in 'ABC'], codes)
        # Single-panel captions with at most one parenthesized single letter or multi-letter units stay single-panel.
        for caption in ('Fig. 1. Time (s), mean ± SD.', 'Fig. 1. Velocity (m/s), mass (kg), mean ± SD.',
                        'Fig. 1. Time in s, mean ± SD.', 'Fig. 1. Mean ± SD in group A.',
                        'Fig. 1. Time (s), mean ± SD in a sample of 5.', 'Fig. 1. A plot of growth, mean ± SD.',
                        'Fig. 1. A bar chart showing mean ± SD.', 'Fig. 1. A bar chart shows mean ± SD.',
                        'Fig. 1. A bar chart displaying mean values (mean ± SD).',
                        'Fig. 1. A bar chart presenting results (mean ± SD).',
                        'Fig. 1. A boxplot displaying mean values (mean ± SD).',
                        'Fig. 1. A box-plot displaying mean values (mean ± SD).',
                        'Fig. 1. A scatterplot showing mean values (mean ± SD).',
                        'Fig. 1. A bar chart is used to compare groups (mean ± SD).',
                        'Fig. 1. A bar chart with error bars showing mean ± SD.',
                        'Fig. 1. A bar chart of weight was used to show mean ± SD.',
                        'Fig. 1. A bar chart shows 50 ± 5 SD.',
                        'Fig. 1. A bar chart shows change in weight as mean ± SD.',
                        'Fig. 1. A bar chart shows fasting glucose as mean ± SD.',
                        'Fig. 1. A bar chart depicts resting heart rate as mean ± SD.',
                        'Fig. 1. A randomized trial illustrates blood pressure as mean ± SD.',
                        'Fig. 1. A representative experiment, mean ± SD.', 'Fig. 1. A dose-response curve, mean ± SD.',
                        'Fig. 1. N = 10. Mean ± SD.', 'Fig. 1. P < 0.05. Mean ± SD.',
                        'Fig. 1. P ≈ 0.05. Mean ± SD.', 'Fig. 1. P < ０.０５. Mean ± SD.',
                        'Fig. 1. N = 10, SD is shown by the error bars.',
                        'Fig. 1. N = 10, mean ± SD on day 5.',
                        'Fig. 1. N = 10, data are shown as mean ± SD for 3 replicates.',
                        'Fig. 1. P < 0.05, (n = 10, mean ± SD).',
                        'Fig. 1. N = 10 and values are shown as mean ± SD.'):
            with self.subTest(caption):
                panel, = self.error_panels(caption)
                self.assertEqual((panel['figureLabel'], panel['ambiguousLabel'], panel['errorBarSpec']), ('1', False, 'SD:1'))
        # Without panelLetter, a multi-panel caption split by a neutral barrier stays held (ambiguous).
        for caption in ('Fig. 1. (A) Growth\n(C) Mean ± SD.', 'Fig. 1. Response\n(A) Growth\n(C) Mean ± SD.',
                        'Fig. 1. Response\n(A) Growth\n(C), Mean ± SD.', 'Fig. 1. Response\n(A), growth\n(C), mean ± SD.',
                        'Fig. 1. Response\nA, growth\nC, mean ± SD.',
                        'Fig. 1. Response\nPanel A shows growth\nPanel C shows mean ± SD.',
                        'Fig. 1. Growth (panel A). Rates (panel C), mean ± SD.',
                        'Fig. 1. Growth (A). Rates (C), mean ± SD.',
                        'Fig. 1. Growth (A, C), mean ± SD.',
                        'Fig. 1. A shows growth, whereas B shows mean ± SD.',
                        'Fig. 1. a shows growth, whereas b shows mean ± SD.',
                        'Fig. 1. Growth, B: Mean ± SD.',
                        'Fig. 1. Growth, B) Mean ± SD.',
                        'Fig. 1. Growth, B, Mean ± SD.',
                        'Fig. 1. Growth, b, Mean ± SD.',
                        'Fig. 1. Growth. Error bars in B represent SD.',
                        'Fig. 1. Growth. Error bars in B denote SD.',
                        'Fig. 1. Growth. Error bars represent SD in B.',
                        'Fig. 1. Growth. Mean ± SD in B, n = 10.',
                        'Fig. 1. Growth. Mean ± SD in (b) only.',
                        'Fig. 1. Growth. Error bars in a show SD.',
                        'Fig. 1. Growth. B shows mean ± SD.',
                        'Fig. 1. Growth. B SHOWS MEAN ± SD.',
                        'Fig. 1. Growth. B estimates are shown as mean ± SD.',
                        'Fig. 1. Growth. b estimates are shown as mean ± SD.',
                        'Fig. 1. Growth. A estimates are shown as mean ± SD.',
                        'Fig. 1. Growth. A Estimates are shown as mean ± SD.',
                        'Fig. 1. Growth. A treatment effects (mean ± SD).',
                        'Fig. 1. A relative changes (mean ± SD).',
                        'Fig. 1. A clinical measures (mean ± SD).',
                        'Fig. 1. A box plots showing mean ± SD.',
                        'Fig. 1. A box plots show mean ± SD.',
                        'Fig. 1. A box plots annotated with mean ± SD.',
                        'Fig. 1. A case reports comparing mean ± SD.',
                        'Fig. 1. A case reports describing outcomes (mean ± SD).',
                        'Fig. 1. A case reports shown here as mean ± SD.',
                        'Fig. 1. A residual plots corresponding to mean ± SD.',
                        'Fig. 1. A probability plots mean ± SD.',
                        'Fig. 1. A clinical trial reports describe changes in weight (mean ± SD).',
                        'Fig. 1. A clinical trial reports also describe outcomes (mean ± SD).',
                        'Fig. 1. A study reports could include mean ± SD.',
                        'Fig. 1. A study reports sometimes show mean ± SD.',
                        'Fig. 1. A study reports tend to include mean ± SD.',
                        'Fig. 1. A study reports sometimes also include mean ± SD.',
                        'Fig. 1. A clinical trial reports described the results as mean ± SD.',
                        'Fig. 1. A clinical trial reports often use mean ± SD.',
                        'Fig. 1. A clinical trial reports list results as mean ± SD.',
                        'Fig. 1. A clinical trial reports presented results as mean ± SD.',
                        'Fig. 1. A clinical trial reports often presented the results as mean ± SD.',
                        'Fig. 1. A clinical trial reports often focus on outcomes (mean ± SD).',
                        'Fig. 1. A study reports often change over time (mean ± SD).',
                        'Fig. 1. A bar chart plots consistently show mean ± SD.',
                        'Fig. 1. A bar chart plots use different colors (mean ± SD).',
                        'Fig. 1. A horizontal bar chart plots use different colors (mean ± SD).',
                        'Fig. 1. A randomized clinical trial reports often focus on outcomes (mean ± SD).',
                        'Fig. 1. A mouse IL\u20116 levels (mean ± SD).',
                        'Fig. 1. A mouse IL-1β levels (mean ± SD).',
                        'Fig. 1. A mouse IL-6 Levels (mean ± SD).',
                        'Fig. 1. A mouse IL-6 LEVELS (mean ± SD).',
                        'Fig. 1. A mouse IL-6 DATA (mean ± SD).',
                        'Fig. 1. A treatment effects—mean ± SD.',
                        'Fig. 1. A trial reporting rates were recorded (mean ± SD).',
                        'Fig. 1. A bar chart reporting rates were recorded (mean ± SD).',
                        'Fig. 1. A 3D-plots (mean ± SD).',
                        'Fig. 1. A mouse 3D-plots (mean ± SD).',
                        'Fig. 1. A 50 ± 5 SD.',
                        'Fig. 1. A −50 ± 5 SD.',
                        'Fig. 1. A +50 ± 5 SD.',
                        'Fig. 1. A patient check-in times (mean ± SD).',
                        'Fig. 1. A carry-over effects (mean ± SD).',
                        'Fig. 1. A serum LDL/HDL ratios (mean ± SD).',
                        'Fig. 1. A drug–placebo differences (mean ± SD).',
                        'Fig. 1. A mouse IL–6 levels (mean ± SD).',
                        'Fig. 1. A program reporting rates show large differences (mean ± SD).',
                        'Fig. 1. A treatment effects-mean ± SD.',
                        'Fig. 1. A serum IL-6 (pg/mL) levels (mean ± SD).',
                        'Fig. 1. A tumor areas (mean ± SD).',
                        'Fig. 1. A blood pressure (mean ± SD).',
                        'Fig. 1. A varies by dose (mean ± SD).',
                        'Fig. 1. Growth. B ≈ 70 ± 5 SD.',
                        'Fig. 1. Growth. Mean ± SD in b only.',
                        'Fig. 1. Growth. B error bars represent SD.',
                        'Fig. 1. Growth\nB: Mean ± SD.', 'Fig. 1. Growth\nB) Mean ± SD.',
                        'Fig. 1. Growth\nB, Mean ± SD.', 'Fig. 1. Growth\nB. Mean ± SD.',
                        'Fig. 1. Growth\nB - Mean ± SD.',
                        'Fig. 1. Growth. (B) Mean ± SD.',
                        'Fig. 1. Growth. B. n = 10, mean ± SD.'):
            for nl in ('\n', '\r\n', '\r'):
                for indent in ('', ' ', '  ', '\t'):
                    with self.subTest(caption=caption, nl=repr(nl), indent=repr(indent)):
                        panel, = self.error_panels(caption.replace('\n', nl + indent))
                        self.assertEqual((panel['figureLabel'], panel['ambiguousLabel'], panel['errorBarSpec']),
                                         (None, True, 'ambiguous'))

    def error_panels(self, caption, top=190, bottom=210):
        chart = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').whisker(145, top, bottom)
        return bounds.extract_vector_chart_bounds(
            chart.doc.tobytes(), [dict(id='fig', pageIndex=0, caption=caption, bbox=list(AREA))])

    def test_17b_error_bars_compare_only_with_the_same_statistic(self):
        def check(panels, verdict, reason, kind, margin='5', **options):
            claim = dict(valueRaw='50', errorMarginRaw=margin, errorType=kind, barLabel='A')
            result = bounds.verify_chart_claim(claim, panels, **options)
            self.assertEqual((result['verdict'], result['reason']), (verdict, reason))
        strict = dict(require_error_type=True)
        for caption, kind, reason in (('Fig. 1. Mean ± 2 SD', 'SD:1', 'error_bar_type_mismatch'),
                                      ('Fig. 1. 99% CI', 'CI:95', 'error_bar_type_mismatch'),
                                      ('Fig. 1. Mean ± SD', 'SE:1', 'error_bar_type_mismatch'),
                                      ('Fig. 1. Mean ± SD', None, 'error_bar_type_unclear'),
                                      ('Fig. 1. Data', 'SD:1', 'error_bar_type_unclear'),
                                      ('Fig. 1. Bars SD or SEM', 'SD:1', 'error_bar_type_unclear')):
            with self.subTest(caption, kind=kind):
                check(self.error_panels(caption), NOT_EVALUABLE, reason, kind, **strict)
                check(self.error_panels(caption), CONSISTENT, None, kind)
        for options in ({}, strict):
            for caption in ('Fig. 1. Whiskers show IQR', 'Fig. 1. Error bars show CI'):
                check(self.error_panels(caption), NOT_EVALUABLE, 'error_bar_type_unsupported', 'SD:1', **options)
        for caption, kind in (('Fig. 1. Mean ± SD', 'SD:1'), ('Fig. 1. Error bars show 95% CI', 'CI:95')):
            check(self.error_panels(caption), CONSISTENT, None, kind, **strict)
            check(self.error_panels(caption), PROVEN, None, kind, margin='15', **strict)
        no_error = dict(valueRaw='50', barLabel='A')
        self.assertEqual(bounds.verify_chart_claim(no_error, self.error_panels('Fig. 1.'), **strict)['verdict'], CONSISTENT)

    def test_17e_error_type_of_another_panel_proves_nothing(self):
        chart = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').whisker(145, 190, 210)
        claim = dict(valueRaw='50', errorMarginRaw='9', errorType='SD:1', barLabel='A')
        for caption, letter, verdict, reason in (
                ('Fig. 1A and 1B. (B) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1B and 1C. (C) Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth. (C) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A. Growth. Fig. 1B. Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (A) Growth\n(B) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. Growth\n(B) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. Growth\n(B) Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A. Growth\nFig. 1B. Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A. Growth\nFig. 1B. Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth. (B) As in\nFig. 1A, mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (B) Current\n(A), mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (B) Current\n(A) versus voltage (V), mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (B) Current\n(A) – voltage (V), mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth. (B) See also\nFig. 1A. Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. (A) Growth\n(C) is shown as mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. (A) Growth\n(C) is shown as mean ± SD.', 'C', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. (A) Growth\n(c) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. (A) Growth\n(c) Mean ± SD.', 'C', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth\n(D) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth\n(D) Mean ± SD.', 'D', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (E) Growth\n(G) is shown as mean ± SD.', 'E', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (E) Growth\n(G) is shown as mean ± SD.', 'G', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth\n(C) Mean ± SD. See Fig. 2A.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (B) Growth\n(A) Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (B) Growth\n(A) – Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (a) Growth. (b) Current\n(A): mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (a) Growth. (b) Current at day 5\n(A): mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. Response\n(A) Growth\n(C) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. Mean ± SD unless otherwise noted\n(B) shows mean ± SEM.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1B. Current\n(A): mean ± SD. Fig. 1A. Growth.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. (A) Growth at day 5 (C) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. (A) Growth at day 5 (C), Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. Growth at day 5 (C) Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1C. (A) Charge (C): mean ± SD. Panel C shows time.', 'C', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth. (B) Charge\n(C): mean ± SD. (C) Time.', 'C', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Growth. (B) Charge\n(C): mean ± SD\n(C) Time.', 'C', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (A) Growth\nFig. 1B. Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (A) The dashed line matches\nFig. 1B. Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. (A) Time\n(s) was measured, mean ± SD. (B) Growth.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. A, Growth.\u00a0B, Mean ± SD.', 'A', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1. A, Growth.\u00a0B, Mean ± SD.', 'B', PROVEN, None),
                ('Fig. 1. (A) Growth. (C) Mean ± SD.', 'C', PROVEN, None),
                ('Fig. 1A. Growth. Fig. 1B. Mean ± SD.', 'B', PROVEN, None),
                ('Fig. 1A and 1B. (A) Growth\n(B) Mean ± SD.', 'B', NOT_EVALUABLE, 'error_bar_type_unclear'),
                ('Fig. 1A and 1B. (B) Mean ± SD.', 'B', PROVEN, None)):
            with self.subTest(caption, letter=letter):
                panels = bounds.extract_vector_chart_bounds(chart.doc.tobytes(), [
                    dict(id='fig', pageIndex=0, caption=caption, panelLetter=letter, bbox=list(AREA))])
                self.assertEqual(panels[0]['figureLabel'], f'1{letter}')
                result = bounds.verify_chart_claim(claim, panels, require_error_type=True)
                self.assertEqual((result['verdict'], result['reason']), (verdict, reason))

    def test_17c_asymmetric_whiskers(self):
        for margin in ('10', '5', '7.5'):   # 10 above the bar at 50, 5 below it
            self.check(self.error_panels('Fig. 1. Mean ± SD', 180, 210), NOT_EVALUABLE, 'asymmetric_error_bar',
                       valueRaw='50', errorMarginRaw=margin, barLabel='A')
        one_sided = self.error_panels('Fig. 1. 95% CI', 190, 200)
        self.check(one_sided, NOT_EVALUABLE, 'asymmetric_error_bar', valueRaw='50', errorMarginRaw='5', barLabel='A')

    def two_panels(self, caption, corners=(None, None), rotation=0, **second):
        chart, items = Chart(), []
        chart.page.set_mediabox((0, 0, 800, 400))
        for shift, corner, extra in zip((0, 400), corners, ({}, second)):
            for y, text in LINEAR.items():
                chart.page.insert_text((shift + 75, y + 3), text, fontsize=8)
                chart.page.draw_line((shift + 95, y), (shift + 100, y), width=.8)
            chart.page.draw_rect((shift + 130, 200, shift + 160, 300), fill=BLUE, color=None)
            if corner:
                chart.page.insert_text((shift + 45, 55), corner, fontsize=10)
            box = pymupdf.Rect(shift + 40, 40, shift + 360, 330)
            items.append(dict(id=f'p{shift}', pageIndex=0, caption=caption, bbox=box, **extra))
        chart.page.set_rotation(rotation)
        for item in items:
            item['bbox'] = list(item['bbox'] * chart.page.rotation_matrix)
        return [(p['figureLabel'], p['ambiguousLabel'], p['errorBarSpec'])
                for p in bounds.extract_vector_chart_bounds(chart.doc.tobytes(), items)]

    def test_17d_panels_of_one_caption_get_their_own_label(self):
        shared, held = 'Fig. 1A and 1B. Error bars: A, SD; B, SEM.', (None, True, 'ambiguous')
        for rotation in (0, 90):
            with self.subTest(rotation=rotation):
                self.assertEqual(self.two_panels(shared, ('A', '(B)'), rotation),
                                 [('1A', False, 'SD:1'), ('1B', False, 'SE:1')])
        self.assertEqual(self.two_panels(shared), [held, held])
        self.assertEqual(self.two_panels(shared, ('A', 'A')), [held, held])
        self.assertEqual(self.two_panels(shared, ('A', 'C')), [('1A', False, 'SD:1'), held])
        self.assertEqual(self.two_panels(shared, ('A', None), panelLetter='B'), [('1A', False, 'SD:1'), ('1B', False, 'SE:1')])
        self.assertEqual(self.two_panels('Figure 2. (a) Growth, SD. (b) Rates, 95% CI.', ('a', 'b')),
                         [('2a', False, 'SD:1'), ('2b', False, 'CI:95')])
        self.assertEqual(self.two_panels('Figure 3. Mean ± SD.'), [held, held])   # one label for two plots

    def test_18_multiplier_in_an_axis_title(self):
        def chart(text, at=(105, 90), **style):
            out = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A')
            out.page.insert_text(at, text, fontsize=8, **style)
            return out.panels()
        claim = dict(valueRaw='50', barLabel='A')
        for text in ('Revenue (in millions of USD)', 'Income (thousands of dollars)', 'Mean annual household income in thousands',
                     'Revenue in millions of USD', 'Cases (in thousands)', 'Cost / billions', 'Millions', '(10^3)', '×10^3', '1e6'):
            with self.subTest(text):
                self.check(chart(text), NOT_EVALUABLE, 'axis_multiplier', **claim)
        for text in ('Patients in hundreds of hospitals', 'Accuracy (%)', 'Rate per 100,000',
                     'Figure 1. Revenue in millions of USD', 'Table 2. Cases (in thousands)'):
            with self.subTest(text):
                self.check(chart(text), CONSISTENT, **claim)
        self.check(chart('Cost (billions)', (62, 230), rotate=90), NOT_EVALUABLE, 'axis_multiplier', **claim)

    def test_18b_multiplier_beyond_the_calibration_area(self):
        chart = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A')
        chart.page.insert_text((70, 60.9), 'Revenue, millions', fontsize=8)
        box = dict(id='fig', pageIndex=0, bbox=[60, 98, 340, 330])   # the title ends above the 32 pt margin
        chart.page.insert_text((70, 20), 'Costs, millions', fontsize=8)
        panels = bounds.extract_vector_chart_bounds(chart.doc.tobytes(), [box])
        self.check(panels, NOT_EVALUABLE, 'axis_multiplier', valueRaw='50', barLabel='A')
        far = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A')
        far.page.insert_text((70, 20), 'Costs, millions', fontsize=8)
        self.check(bounds.extract_vector_chart_bounds(far.doc.tobytes(), [box]), CONSISTENT, valueRaw='50', barLabel='A')

    def test_18c_scientific_x_ticks_are_not_a_multiplier(self):
        for ticks in (('1e0', '1e1', '1e2'), ('10^0', '10^1', '10^2')):
            with self.subTest(ticks):
                chart = Chart().y_axis(LINEAR).x_axis(dict(zip((100, 200, 300), ticks))).curve(self.RISE, BLUE)
                self.check(chart.panels(), CONSISTENT, valueRaw='40', xValue='10')
                self.check(chart.panels(), PROVEN, valueRaw='80', xValue='10')

    TOP_LOOSE = {180: 2, 240: 1}

    def log_boxes(self, decades, bottom, *lines, untick=None, x_ticks=(), width=.5, right=None):
        """Two boxes that end at one height, over horizontal lines from x 100 to 300."""
        chart = Chart().log_axis(decades)
        for y, power in (untick or {}).items():
            chart.page.insert_text((78, y + 3), '10', fontsize=8)
            chart.page.insert_text((87.2, y - 1), str(power), fontsize=5.6)
        if right:
            chart.y_axis(right, side='right')
        for y in lines:
            chart.page.draw_line((100, y), (300, y), width=width)
        for x in x_ticks:
            chart.page.draw_line((x, bottom), (x, bottom + 5), width=.8)
        return chart.bar(130, 190, bottom, 'A').bar(210, 200, bottom, 'B').panels()

    def test_19_log_minor_grid_line_is_not_a_baseline(self):
        low = {120: 3, 180: 2, 240: 1}
        nine, two = 242.74545, 281.9382
        cases = (('9 beside the origin, top tick unmarked', self.log_boxes(self.TOP_LOOSE, nine, nine, untick={120: 3})),
                 ('9 with 10 in reach', self.log_boxes(DECADES, nine, nine)),
                 ('2 beyond the ticks', self.log_boxes(low, two, two)),
                 ('2 beyond the ticks with x ticks', self.log_boxes(low, two, two, x_ticks=(145, 225))),
                 ('with a reference line', self.log_boxes(DECADES, two, two, 150)),
                 ('some of the decade', self.log_boxes(DECADES, two, two, 271.37, 263.876)),
                 ('right origin on the line', self.log_boxes(low, 281.938, 281.938, right={120: '100', 201: '50', 282: '0'})))
        for name, panels in cases:
            with self.subTest(name):
                self.check(panels, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='30', barLabel='A', axisSide='left')

    def test_19b_log_baseline_on_a_decade(self):
        low = {120: 3, 180: 2, 240: 1}
        cases = (('origin tick', self.log_boxes(DECADES, 300, 300)),
                 ('origin tick among minor lines', self.log_boxes(DECADES, 300, 300, 281.9382, 271.37)),
                 ('spine beyond the ticks', self.log_boxes(low, 300, 300, x_ticks=(145, 225), width=.8)))
        for name, panels in cases:
            with self.subTest(name):
                self.check(panels, CONSISTENT, valueRaw='68', barLabel='A')
                self.check(panels, PROVEN, valueRaw='30', barLabel='A')
        grid = self.log_boxes(low, 300, 300)   # no x tick: a grid line at an unlabelled decade
        self.check(grid, NOT_EVALUABLE, 'no_native_vector_geometry', valueRaw='30', barLabel='A')

    def test_19c_log_minor_line_in_the_legend_style(self):
        chart = Chart().log_axis(DECADES).x_axis(self.NUMERIC).legend(('Ours', BLUE), ('Base', RED), line=True)
        chart.curve(self.RISE, BLUE).curve([(100, 221.9382), (300, 221.9382)], RED)   # the value 20
        self.check(chart.panels(), NOT_EVALUABLE, 'ambiguous_series', valueRaw='90', xValue='0', seriesLabel='Base')
        self.check(chart.panels(), NOT_EVALUABLE, 'occluded_curve', valueRaw='90', xValue='10', seriesLabel='Ours')

    def test_20_selectors_are_checked(self):
        panels = Chart().y_axis(LINEAR).bar(130, 200, 300, 'A').panels()
        for bad in (dict(axisSide='L'), dict(axisSide=''), dict(metricKind='average')):
            self.check(panels, NOT_EVALUABLE, 'invalid_claim_selector', valueRaw='50', barLabel='A', **bad)
        self.check(panels, CONSISTENT, valueRaw='50', barLabel='A', axisSide='left', metricKind='value')

    def test_21_mixed_percent_units_stay_open(self):
        panels = Chart().y_axis(PERCENT).bar(130, 175.2, 300, 'A').whisker(145, 173.6, 176.8).panels()
        self.check(panels, NOT_EVALUABLE, 'unit_mismatch', valueRaw='62.4%', errorMarginRaw='0.8', barLabel='A')


if __name__ == '__main__':
    unittest.main()
