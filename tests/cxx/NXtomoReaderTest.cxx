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
#include "PythonUtilities.h"

#include "TomvizTest.h"

using namespace tomviz;

namespace {
int criticalMessages = 0;

void countCritical(QtMsgType type, const QMessageLogContext&,
                   const QString& message)
{
  if (type == QtCriticalMsg) {
    ++criticalMessages;
    qInfo() << "critical:" << message;
  }
}
} // namespace

class NXtomoReaderTest : public QObject
{
  Q_OBJECT

private:
  QTemporaryDir m_dir;

  QString write(const QString& name, const QString& body)
  {
    QString path = m_dir.filePath(name);
    QString script = QStringLiteral("import h5py, numpy as np\n"
                                    "with h5py.File(r'%1', 'w') as f:\n")
                       .arg(path) +
                     body;
    Python python;
    return PyRun_SimpleString(script.toUtf8().constData()) == 0 ? path
                                                                : QString();
  }

private slots:
  void initTestCase()
  {
    QVERIFY(m_dir.isValid());
    // Registering stores the reader list in the application's settings.
    QStandardPaths::setTestModeEnabled(true);
    FileFormatManager::instance().registerPythonReaders();
    QVERIFY(FileFormatManager::instance().pythonReaderFactory("nxs"));
    qInstallMessageHandler(countCritical);
  }

  void init() { criticalMessages = 0; }

  // The projections of an NXtomo file (a flat, then two projections of
  // 3 x 4 pixels) open as a tilt series.
  void nxtomoProjectionsAreRead()
  {
    QString path = write(
      "scan.nxs",
      "    g = f.create_group('entry/tomo')\n"
      "    g['definition'] = 'NXtomo'\n"
      "    g['instrument/detector/data'] = np.ones((3, 3, 4), np.uint16)\n"
      "    g['instrument/detector/image_key'] = [1, 0, 0]\n"
      "    g['sample/rotation_angle'] = [0.0, 0.0, 90.0]\n");
    QVERIFY(!path.isEmpty());

    auto result = readImageData({ path });
    QVERIFY(result.imageData);
    int dims[3];
    result.imageData->GetDimensions(dims);
    QCOMPARE(dims[0], 3);
    QCOMPARE(dims[1], 4);
    QCOMPARE(dims[2], 2);
    auto* angles = result.imageData->GetFieldData()->GetArray("tilt_angles");
    QVERIFY(angles);
    QVERIFY(qAbs(angles->GetComponent(1, 0) - 90.0) < 1e-9);
    QCOMPARE(criticalMessages, 0);
  }

  // An NXtomo file the reader rejects (3 frames, 2 angles) stops there
  // with an error, so that no other reader opens its raw frames.
  void rejectedFilesStopWithAnError()
  {
    QString path = write(
      "bad.nxs",
      "    g = f.create_group('entry/tomo')\n"
      "    g['definition'] = 'NXtomo'\n"
      "    g['instrument/detector/data'] = np.ones((3, 3, 4), np.uint16)\n"
      "    g['sample/rotation_angle'] = [0.0, 90.0]\n");
    QVERIFY(!path.isEmpty());

    auto result = readImageData({ path });
    QVERIFY(!result.imageData);
    QVERIFY(result.error.contains("bad.nxs"));
  }

  // Other .nxs files are read by the HDF5 reader, as before, without an
  // error message.
  void otherNexusFilesAreReadAsBefore()
  {
    QString path = write(
      "plain.nxs", "    f['volume'] = np.ones((5, 4, 3), dtype=np.float32)\n");
    QVERIFY(!path.isEmpty());

    auto result = readImageData({ path });
    QVERIFY(result.imageData);
    int dims[3];
    result.imageData->GetDimensions(dims);
    QCOMPARE(dims[0] * dims[1] * dims[2], 60);
    QVERIFY(!result.imageData->GetFieldData()->GetArray("tilt_angles"));
    QVERIFY(result.error.isEmpty());
    QCOMPARE(criticalMessages, 0);
  }

  // A file laid out like NXtomo but defined as something else reaches the
  // Python reader, which passes it on to the HDF5 reader.
  void declinedFilesGoToTheHdf5Reader()
  {
    QString path = write(
      "other.nxs",
      "    g = f.create_group('entry')\n"
      "    g['definition'] = 'NXxas'\n"
      "    g['instrument/detector/data'] = np.ones((3, 3, 4), np.uint16)\n"
      "    g['sample/rotation_angle'] = [0.0, 0.0, 90.0]\n");
    QVERIFY(!path.isEmpty());

    auto result = readImageData({ path });
    QVERIFY(result.imageData);
    int dims[3];
    result.imageData->GetDimensions(dims);
    QCOMPARE(dims[0] * dims[1] * dims[2], 36);
    QCOMPARE(criticalMessages, 0);
  }
};

int main(int argc, char** argv)
{
  QApplication app(argc, argv);

  pqPVApplicationCore appCore(argc, argv);

  Python::initialize();

  NXtomoReaderTest tc;
  return QTest::qExec(&tc, argc, argv);
}

#include "NXtomoReaderTest.moc"
