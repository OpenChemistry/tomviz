/* This source file is part of the Tomviz project, https://tomviz.org/.
   It is released under the 3-Clause BSD License, see "LICENSE". */

#pragma push_macro("slots")
#undef slots
#include "vtkPython.h" // must be first
#pragma pop_macro("slots")

#include <QApplication>
#include <QStandardPaths>
#include <QTemporaryDir>
#include <QTest>

#include <pqPVApplicationCore.h>

#include <vtkDataArray.h>
#include <vtkFieldData.h>
#include <vtkImageData.h>

#include "FileFormatManager.h"
#include "FileReader.h"
#include "GenericHDF5Format.h"
#include "PythonUtilities.h"

#include "TomvizTest.h"

using namespace tomviz;

class HyperSpyReaderTest : public QObject
{
  Q_OBJECT

private:
  QTemporaryDir m_dir;

  bool runPython(const QString& script)
  {
    Python python;
    return PyRun_SimpleString(script.toUtf8().constData()) == 0;
  }

  // A tilt series of three 4 x 3 images at -60, 0 and 60 degrees, 0.5 nm
  // pixels, saved as ETSpy saves one (hyperspy.py describes the format).
  QString writeTiltSeries(const QString& name)
  {
    QString path = m_dir.filePath(name);
    QString script =
      QStringLiteral(
        "import h5py, numpy as np\n"
        "with h5py.File(r'%1', 'w') as f:\n"
        "    f.attrs['file_format'] = 'HyperSpy'\n"
        "    g = f.create_group('Experiments/__unnamed__')\n"
        "    g['data'] = np.arange(36, dtype=np.float32).reshape(3, 3, 4)\n"
        "    for i, (name, n, units, nav, scale, offset) in enumerate([\n"
        "            ('Projections', 3, 'degrees', True, 60.0, -60.0),\n"
        "            ('y', 3, 'nm', False, 0.5, 0.0),\n"
        "            ('x', 4, 'nm', False, 0.5, 0.0)]):\n"
        "        a = g.create_group('axis-%d' % i)\n"
        "        a.attrs.update(name=name, size=n, units=units,\n"
        "                       navigate=nav, scale=scale, offset=offset)\n")
        .arg(path);
    return runPython(script) ? path : QString();
  }

  // A spectrum image, (y, x, energy), as HyperSpy saves a Signal1D.
  QString writeSpectrumImage(const QString& name)
  {
    QString path = m_dir.filePath(name);
    QString script =
      QStringLiteral(
        "import h5py, numpy as np\n"
        "with h5py.File(r'%1', 'w') as f:\n"
        "    g = f.create_group('Experiments/__unnamed__')\n"
        "    g['data'] = np.ones((3, 4, 5), dtype=np.float32)\n"
        "    for i, nav in enumerate([True, True, False]):\n"
        "        g.create_group('axis-%d' % i).attrs['navigate'] = nav\n")
        .arg(path);
    return runPython(script) ? path : QString();
  }

  // A plain HDF5 file with one 3D dataset.
  QString writePlainHdf5(const QString& name)
  {
    QString path = m_dir.filePath(name);
    QString script =
      QStringLiteral("import h5py, numpy as np\n"
                     "with h5py.File(r'%1', 'w') as f:\n"
                     "    f['volume'] = np.ones((5, 4, 3), dtype=np.float32)\n")
        .arg(path);
    return runPython(script) ? path : QString();
  }

private slots:
  void initTestCase()
  {
    QVERIFY(m_dir.isValid());
    // Registering stores the reader list in the application's settings.
    QStandardPaths::setTestModeEnabled(true);
    FileFormatManager::instance().registerPythonReaders();
    QVERIFY(FileFormatManager::instance().pythonReaderFactory("hspy"));
  }

  // A .hspy file opens as a tilt series, with its angles and pixel size.
  void hyperSpyTiltSeriesIsRead()
  {
    QString path = writeTiltSeries("tilts.hspy");
    QVERIFY(!path.isEmpty());
    QVERIFY(GenericHDF5Format::isHyperSpy(path.toStdString()));

    auto result = readImageData({ path });
    QVERIFY(result.imageData);
    int dims[3];
    result.imageData->GetDimensions(dims);
    QCOMPARE(dims[0], 4);
    QCOMPARE(dims[1], 3);
    QCOMPARE(dims[2], 3);
    double spacing[3];
    result.imageData->GetSpacing(spacing);
    QVERIFY(qAbs(spacing[0] - 0.5) < 1e-9);
    auto* angles = result.imageData->GetFieldData()->GetArray("tilt_angles");
    QVERIFY(angles);
    QCOMPARE(angles->GetNumberOfTuples(), vtkIdType(3));
    QVERIFY(qAbs(angles->GetComponent(0, 0) + 60.0) < 1e-9);
    QVERIFY(qAbs(angles->GetComponent(2, 0) - 60.0) < 1e-9);
  }

  // A .hspy file without /Experiments, a HyperSpy file the HyperSpy reader
  // refuses, and a HyperSpy file renamed to .h5, are read by the generic
  // HDF5 reader as before.
  void otherHdf5FilesAreReadAsBefore()
  {
    QString plain = writePlainHdf5("plain.hspy");
    QVERIFY(!plain.isEmpty());
    QVERIFY(!GenericHDF5Format::isHyperSpy(plain.toStdString()));
    auto result = readImageData({ plain });
    QVERIFY(result.imageData);
    int dims[3];
    result.imageData->GetDimensions(dims);
    QCOMPARE(dims[0] * dims[1] * dims[2], 60);

    // What the HyperSpy reader refuses still opens as plain HDF5.
    QString spectra = writeSpectrumImage("spectra.hspy");
    QVERIFY(!spectra.isEmpty());
    QVERIFY(GenericHDF5Format::isHyperSpy(spectra.toStdString()));
    result = readImageData({ spectra });
    QVERIFY(result.imageData);
    result.imageData->GetDimensions(dims);
    QCOMPARE(dims[0] * dims[1] * dims[2], 60);

    QString renamed = writeTiltSeries("tilts.h5");
    QVERIFY(!renamed.isEmpty());
    result = readImageData({ renamed });
    QVERIFY(result.imageData);
    QVERIFY(!result.imageData->GetFieldData()->GetArray("tilt_angles"));
  }
};

int main(int argc, char** argv)
{
  QApplication app(argc, argv);

  pqPVApplicationCore appCore(argc, argv);

  Python::initialize();

  HyperSpyReaderTest tc;
  return QTest::qExec(&tc, argc, argv);
}

#include "HyperSpyReaderTest.moc"
