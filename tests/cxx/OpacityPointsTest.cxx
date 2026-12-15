/* This source file is part of the Tomviz project, https://tomviz.org/.
   It is released under the 3-Clause BSD License, see "LICENSE". */

#include <QTest>

#include <vtkContextMouseEvent.h>
#include <vtkContextScene.h>
#include <vtkNew.h>
#include <vtkPiecewiseFunction.h>

#include "vtkChartHistogram.h"
#include "vtkCustomPiecewiseControlPointsItem.h"

namespace {

// Outside a chart, an item's screen and data coordinates are the same
vtkContextMouseEvent mouseAt(int button, float x, float y)
{
  vtkContextMouseEvent event;
  event.SetButton(button);
  event.SetPos(vtkVector2f(x, y));
  event.SetScenePos(vtkVector2f(x, y));
  return event;
}

} // namespace

class OpacityPointsTest : public QObject
{
  Q_OBJECT

private slots:
  void middleClickRemovesAPoint()
  {
    vtkNew<vtkPiecewiseFunction> opacity;
    opacity->AddPoint(0, 0);
    opacity->AddPoint(40, 0.2);
    opacity->AddPoint(100, 1);
    vtkNew<vtkCustomPiecewiseControlPointsItem> points;
    points->SetPiecewiseFunction(opacity);
    vtkNew<vtkContextScene> scene;
    scene->AddItem(points);

    auto click = mouseAt(vtkContextMouseEvent::MIDDLE_BUTTON, 40, 0.2);
    QVERIFY(points->MouseButtonPressEvent(click));
    points->MouseButtonReleaseEvent(click);
    QCOMPARE(opacity->GetSize(), 2);
  }

  void middleDoubleClickKeepsTheContour()
  {
    vtkNew<vtkChartHistogram> chart;
    vtkNew<vtkContextScene> scene;
    scene->AddItem(chart);
    chart->SetContourValue(10);

    chart->MouseDoubleClickEvent(
      mouseAt(vtkContextMouseEvent::MIDDLE_BUTTON, 50, 50));
    QCOMPARE(chart->GetContourValue(), 10.0);
  }
};

QTEST_GUILESS_MAIN(OpacityPointsTest)
#include "OpacityPointsTest.moc"
