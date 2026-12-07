from pathlib import Path
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak
from reportlab.lib.pagesizes import letter

OUT = 'output/pdf/AIS_Congestion_Near_Miss_Findings.pdf'
styles = getSampleStyleSheet()
styles.add(ParagraphStyle(name='ReportTitle', parent=styles['Title'], fontSize=19, leading=23, textColor=colors.HexColor('#12364a'), spaceAfter=10))
styles.add(ParagraphStyle(name='SectionX', parent=styles['Heading2'], textColor=colors.HexColor('#0c666d'), spaceBefore=10, spaceAfter=5))
styles.add(ParagraphStyle(name='BodyX', parent=styles['BodyText'], fontSize=9.5, leading=13.5, spaceAfter=7))
styles.add(ParagraphStyle(name='SmallX', parent=styles['BodyText'], fontSize=8, leading=11, spaceAfter=5))
def p(text, style='BodyX'): return Paragraph(text, styles[style])
def table(rows, widths):
    rows = [[p(str(c), 'SmallX') for c in row] for row in rows]
    t = Table(rows, colWidths=widths, repeatRows=1, hAlign='LEFT')
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#dbecef')),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#f4f8f9')]),('GRID',(0,0),(-1,-1),0.35,colors.HexColor('#c6d4d8')),('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),6),('RIGHTPADDING',(0,0),(-1,-1),6),('TOPPADDING',(0,0),(-1,-1),5),('BOTTOMPADDING',(0,0),(-1,-1),4)]))
    return t
def footer(canvas, doc):
    canvas.setFont('Helvetica',8); canvas.setFillColor(colors.HexColor('#5a6d75'))
    canvas.drawString(54,38,'AIS study | exploratory analysis | 7 December 2026')
    canvas.drawRightString(558,38,f'{doc.page}')
doc = SimpleDocTemplate(OUT, pagesize=letter, rightMargin=54,leftMargin=54,topMargin=45,bottomMargin=55)
story = [p('Port Congestion and AIS Near-Miss Candidates','ReportTitle'),
         p('Exploratory findings for New York/New Jersey, Los Angeles and Houston','BodyX'),
         p('<b>Key finding.</b> Hours with more vessels in the expert-defined study rectangles had more AIS encounters flagged for review at all three ports. This is a count association, not proof that congestion caused near misses or increased risk per vessel.'),
         p('Study and outcome','SectionX'),
         p('The compact AIS report covers 451 completed dates from 6 April 2025 through 30 June 2026: 10,824 hourly observations per port, or 32,472 port-hours in total. The outcome combines elevated-priority candidates and cases labelled likely near miss for human review. These are screening results, not confirmed near misses, collisions, or officially reported incidents.'),
         p('Congestion is the hourly count of unique non-excluded moving plus anchored vessels inside each expert-provided rectangle. Density is that count divided by the rectangle area. Because the rectangle is fixed within each port, count and density have the same within-port ordering.'),
         p('Port comparisons','SectionX'),
         table([['Port','Rectangle<br/>km²','Mean<br/>ships/hour','Mean density<br/>ships/km²','Review<br/>candidates'],['NY/NJ','188.39','2.01','0.0107','461'],['Los Angeles','274.63','8.11','0.0295','2,725'],['Houston','1,619.75','52.61','0.0325','1,369']], [100,75,90,105,95]),
         Spacer(1,8),
         p('The candidate totals consist of 222 likely-for-review and 239 elevated-priority events in NY/NJ; 230 and 2,495 in Los Angeles; and 196 and 1,173 in Houston. The two labels should not be treated as equivalent to verified incidents.','SmallX'),
         p('Different rectangle sizes limit direct comparison of raw ship counts. Houston has more ships per hour, but its density is similar to Los Angeles because its rectangle is much larger.'),
         PageBreak(),
         p('Regression results','SectionX'),
         p('Separate Poisson count regressions were fitted for each port with vessel count, calendar-month indicators and UTC hour-of-day indicators. Standard errors were clustered by date. The table reports the modelled relative change per additional ship in the same hour, holding those time indicators constant.'),
         table([['Port','Rate ratio per<br/>additional ship','95% interval<br/>for rate ratio','p-value'],['NY/NJ','1.541','1.454 - 1.634','< 0.0001'],['Los Angeles','1.068','1.056 - 1.080','< 0.0001'],['Houston','1.036','1.027 - 1.044','< 0.0001']], [115,125,140,85]),
         Spacer(1,6),
         p('The estimates correspond to approximately 54.1%, 6.8%, and 3.6% higher candidate counts per extra ship, respectively. They describe associations in this dataset and model. The linear count term is on the log scale; a constant percentage change per additional ship is an assumption.'),
         p('Observed congestion bands','SectionX'),
         table([['Port','Lower-count hours','Candidates per<br/>1,000 hours','Higher-count hours','Candidates per<br/>1,000 hours'],['NY/NJ','0-1 ships','0.0','4 or more','163.5'],['Los Angeles','0-4 ships','35.3','12 or more','634.4'],['Houston','0-46 ships','62.9','59 or more','206.8']], [90,95,95,90,95]),
         Spacer(1,6),
         p('These descriptive bands are unadjusted and were defined separately within each port. The models and raw band rates answer related but different questions.'),
         p('Interpretation and limitations','SectionX'),
         p('More vessels create more possible vessel pairs. In particular, a two-vessel encounter cannot arise when only one eligible vessel is present. Consequently, higher counts do not establish higher risk per vessel or per pair. The dataset is observational; ship type, vessel movements, weather, AIS coverage, time-dependent reporting and other factors may affect the counts. Houston and LA showed overdispersion; date-clustered uncertainty helps with within-date dependence but does not resolve every model limitation. The expert rectangles do not independently verify whether a candidate is near a berth.'),
         p('Data and reproducibility','SectionX'),
         p('Source: local historical_no_moored_near_miss_report/study.sqlite, traffic_hour, port_day and encounter tables. Analysis: output/analysis/investigate_congestion.py. Counts are assigned to the hour of the first AIS flag. The analysis was run on 7 December 2026.','SmallX')]

# Append the tide analysis from reproducible model output.
import json
tide = json.loads(Path('output/analysis/tide_near_misses.json').read_text())
names = {'Port_of_NY_NJ':'NY/NJ', 'Port_of_LA':'Los Angeles', 'Port_of_Houston':'Houston'}
story += [
    PageBreak(),
    p('Tide Height and Near-Miss Candidates', 'ReportTitle'),
    p('The adjusted models show no clear linear association between predicted tide height and hourly candidate counts at any of the three ports. All three 95% confidence intervals include a rate ratio of 1. This does not establish that tides have no effect.'),
    p('Data and matching', 'SectionX'),
    p('The analysis uses the same 451 completed AIS dates and 32,472 port-hours as the congestion study. Hourly tide predictions from the National Oceanic and Atmospheric Administration (NOAA) match every traffic hour, with zero missing hours. Heights are metres relative to Mean Lower Low Water (MLLW), a local tidal reference. Predictions are matched to the UTC start of the hour, and candidates are counted by first-flag hour. Zero-candidate hours remain in the analysis.'),
]
station_rows = [['Port','NOAA station','Tide range, m']]
for result in tide['ports']:
    station = ', '.join(f'{key} {value}' for key,value in result['stations'].items())
    station_rows.append([names[result['port']],station,
                         f"{result['minimum_m']:.3f} to {result['maximum_m']:.3f}"])
story += [table(station_rows,[80,285,100]),
    p('Adjusted associations', 'SectionX'),
    p('Separate Poisson regressions include tide height, unique moving plus anchored vessel count, calendar month and UTC hour of day. Standard errors are clustered by date. Rate ratios below describe a one-metre increase in predicted tide height, holding the included covariates constant.')]
rows = [['Port','Rate ratio per metre','95% confidence interval','p-value']]
for result in tide['ports']:
    model = result['models'][-1]
    rows.append([names[result['port']],f"{model['rr_per_metre']:.3f}",
                 f"{model['lower']:.3f} to {model['upper']:.3f}",f"{model['p']:.3f}"])
story += [table(rows,[80,125,160,100]),
    p('Interpretation', 'SectionX'),
    p('The estimated changes per metre are approximately +6.9% for NY/NJ, -2.9% for Los Angeles and +21.2% for Houston. Uncertainty is substantial, particularly for Houston. The time-adjusted models without ship count also have confidence intervals that include 1. These exploratory results provide no clear evidence of a linear tide-height association under the fitted specifications.'),
    p('Limits and reproducibility', 'SectionX'),
    p('Predicted tide height excludes weather-driven water-level anomalies and does not measure tidal current speed, flood/ebb phase, under-keel clearance, or vessel draft. A shore station can differ from conditions at the encounter location. Port-specific datums limit direct height comparisons across ports. The model assumes a linear tide effect on log counts. Nonlinear and lagged effects remain untested. Traffic counts do not measure the number of exposed vessel pairs, and clustering by date does not remove all confounding or temporal dependence.'),
    p('Sources: study.sqlite port_day_context, traffic_hour and encounter tables. Analysis: output/analysis/investigate_tide.py; results: tide_near_misses.json and tide_near_misses.md. Historical predictions were reused without additional API requests. Analysis run 7 December 2026.', 'SmallX')]
doc.build(story,onFirstPage=footer,onLaterPages=footer)
print(OUT)
