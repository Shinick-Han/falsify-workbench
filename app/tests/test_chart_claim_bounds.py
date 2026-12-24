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


if __name__ == '__main__':
    unittest.main()
