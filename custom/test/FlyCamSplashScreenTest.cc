#include "FlyCamSplashScreen.h"

#include <QtCore/QElapsedTimer>
#include <QtCore/QTimer>
#include <QtGui/QGuiApplication>
#include <QtGui/QPixmap>
#include <QtTest/QSignalSpy>
#include <QtTest/QTest>

class FlyCamSplashScreenTest : public QObject
{
    Q_OBJECT

private slots:
    void initTestCase()
    {
        QGuiApplication::setQuitOnLastWindowClosed(false);
        QVERIFY(!QPixmap(QStringLiteral(":/flycam/branding/flycam_logo.png")).isNull());
    }

    void minimumDurationAndHandoff_data()
    {
        QTest::addColumn<QWindow::Visibility>("visibility");
        QTest::newRow("windowed") << QWindow::Windowed;
        QTest::newRow("maximized") << QWindow::Maximized;
        QTest::newRow("fullscreen") << QWindow::FullScreen;
    }

    void minimumDurationAndHandoff()
    {
        QFETCH(QWindow::Visibility, visibility);
        QWindow mainWindow;
        mainWindow.setVisibility(visibility);
        FlyCamSplashScreen splash;
        // A fast startup may finish before the splash receives its first expose event.
        splash.finish(&mainWindow);
        QVERIFY(!mainWindow.isVisible());

        QElapsedTimer elapsed;
        elapsed.start();
        splash.show();
        QVERIFY(QTest::qWaitForWindowExposed(&splash));
        QTimer::singleShot(2000, &splash, [&splash]() { splash.resize(841, 390); });
        QTRY_VERIFY_WITH_TIMEOUT(!splash.isVisible(), 4000);
        QVERIFY2(elapsed.elapsed() >= 2500, "Splash closed before its minimum display duration");
        QVERIFY2(elapsed.elapsed() < 4000, "A repaint restarted the splash countdown");
        QCOMPARE(mainWindow.visibility(), visibility);
    }

    void waitsForSlowStartup()
    {
        FlyCamSplashScreen splash;
        splash.show();
        QVERIFY(QTest::qWaitForWindowExposed(&splash));

        QTimer startupTimer;
        startupTimer.setSingleShot(true);
        startupTimer.setTimerType(Qt::PreciseTimer);
        QSignalSpy startupReady(&startupTimer, &QTimer::timeout);
        startupTimer.start(2800);
        QVERIFY(startupReady.wait(4500));
        QVERIFY(splash.isVisible());

        QWindow mainWindow;
        splash.finish(&mainWindow);
        QVERIFY(!splash.isVisible());
        QVERIFY(mainWindow.isVisible());
    }

    void destroyedMainWindowIsSafe()
    {
        FlyCamSplashScreen splash;
        auto mainWindow = std::make_unique<QWindow>();
        splash.finish(mainWindow.get());
        splash.show();
        QVERIFY(QTest::qWaitForWindowExposed(&splash));
        mainWindow.reset();
        QTRY_VERIFY_WITH_TIMEOUT(!splash.isVisible(), 4000);
    }

    void failedStartupClosesSplash()
    {
        FlyCamSplashScreen splash;
        splash.show();
        splash.finish(nullptr);
        QVERIFY(!splash.isVisible());
    }
};

QTEST_MAIN(FlyCamSplashScreenTest)
#include "FlyCamSplashScreenTest.moc"
