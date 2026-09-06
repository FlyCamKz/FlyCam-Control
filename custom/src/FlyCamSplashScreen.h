#pragma once

#include <memory>

#include <QtCore/QPointer>
#include <QtCore/QTimer>
#include <QtGui/QBackingStore>
#include <QtGui/QWindow>

class QExposeEvent;
class QResizeEvent;

class FlyCamSplashScreen final : public QWindow
{
public:
    explicit FlyCamSplashScreen(QWindow *parent = nullptr);

    // Hand off only after the logo has been painted for at least 2.5 seconds.
    void finish(QWindow *mainWindow);

protected:
    void exposeEvent(QExposeEvent *event) final;
    void resizeEvent(QResizeEvent *event) final;

private:
    void _render();
    void _finishIfReady();

    std::unique_ptr<QBackingStore> _backingStore;
    QTimer _minimumDisplayTimer;
    QPointer<QWindow> _mainWindow;
    QWindow::Visibility _mainWindowVisibility = QWindow::Windowed;
    bool _hasRendered = false;
    bool _readyToFinish = false;
};
