/* This source file is part of the Tomviz project, https://tomviz.org/.
   It is released under the 3-Clause BSD License, see "LICENSE". */

#ifndef tomvizvtkCustomPiecewiseControlPointsItem_h
#define tomvizvtkCustomPiecewiseControlPointsItem_h

#include <vtkPiecewiseControlPointsItem.h>

class vtkContextMouseEvent;

// Opacity control points for the histogram: points are added only near the
// opacity function, so a double click elsewhere places the contour; a
// middle click on a point removes it; right clicks are ignored.
class vtkCustomPiecewiseControlPointsItem : public vtkPiecewiseControlPointsItem
{
public:
  vtkTypeMacro(
    vtkCustomPiecewiseControlPointsItem,
    vtkPiecewiseControlPointsItem) static vtkCustomPiecewiseControlPointsItem* New();

  // Override to add points only near the function, and to ignore right
  // clicks.
  bool MouseButtonPressEvent(const vtkContextMouseEvent& mouse) override;

  // Override to ignore double clicks with buttons other than the left one
  bool MouseDoubleClickEvent(const vtkContextMouseEvent& mouse) override;

protected:
  vtkCustomPiecewiseControlPointsItem();
  virtual ~vtkCustomPiecewiseControlPointsItem();

  // Utility function to determine whether a position is near the piecewise
  // function.
  bool PointNearPiecewiseFunction(const double pos[2]);

private:
  vtkCustomPiecewiseControlPointsItem(
    const vtkCustomPiecewiseControlPointsItem&); // Not implemented.
  void operator=(
    const vtkCustomPiecewiseControlPointsItem&); // Not implemented.
};

#endif // tomvizvtkCustomPiecewiseControlPointsItem_h
