#pragma once

#include <QtCore/QElapsedTimer>
#include <QtCore/QHash>
#include <QtCore/QJsonObject>
#include <QtCore/QObject>
#include <QtCore/QPointer>
#include <QtCore/QProcess>
#include <QtCore/QQueue>
#include <QtCore/QTimer>
#include <QtNetwork/QNetworkAccessManager>

class QNetworkReply;
class Vehicle;

class DispatcherClient : public QObject
{
    Q_OBJECT

    Q_PROPERTY(bool enabled READ enabled WRITE setEnabled NOTIFY configurationChanged)
    Q_PROPERTY(QString serverUrl READ serverUrl WRITE setServerUrl NOTIFY configurationChanged)
    Q_PROPERTY(QString apiKey READ apiKey WRITE setApiKey NOTIFY configurationChanged)
    Q_PROPERTY(bool serverReachable READ serverReachable NOTIFY connectionStateChanged)
    Q_PROPERTY(QString statusText READ statusText NOTIFY connectionStateChanged)
    Q_PROPERTY(QString lastTelemetryUtc READ lastTelemetryUtc NOTIFY connectionStateChanged)
    Q_PROPERTY(int connectedVehicleCount READ connectedVehicleCount NOTIFY vehicleCountChanged)

public:
    explicit DispatcherClient(QObject* parent = nullptr);
    ~DispatcherClient() override;

    static DispatcherClient* instance();

    bool enabled() const { return _enabled; }
    QString serverUrl() const { return _serverUrl; }
    QString apiKey() const { return _apiKey; }
    bool serverReachable() const { return _serverReachable; }
    QString statusText() const;
    QString lastTelemetryUtc() const { return _lastTelemetryUtc; }
    int connectedVehicleCount() const;

    void setEnabled(bool enabled);
    void setServerUrl(const QString& serverUrl);
    void setApiKey(const QString& apiKey);

    Q_INVOKABLE void sendNow();
    Q_INVOKABLE QString dashboardUrl(const QString& serverUrl, bool monitor) const;

signals:
    void configurationChanged();
    void connectionStateChanged();
    void vehicleCountChanged();

private:
    struct SampleTimes {
        QElapsedTimer contact;
        QElapsedTimer heartbeat;
        QElapsedTimer flightState;
        QElapsedTimer position;
        QElapsedTimer relativeAltitude;
        QElapsedTimer groundSpeed;
        QElapsedTimer battery;
        bool usesAltitudeMessage = false;
        bool usesGlobalPosition = false;
    };

    bool _usesBundledLocalServer() const;
    void _startBundledLocalServer();
    void _stopBundledLocalServer();
    void _watchVehicle(Vehicle* vehicle);
    void _cancelTelemetry();
    void _sendTelemetry();
    void _sendNextTelemetry();
    QJsonObject _telemetryForVehicle(Vehicle* vehicle) const;
    void _sendEvent(const QJsonObject& event);
    void _handleReply();
    void _setConnectionState(bool reachable, const QString& errorText = QString());
    void _loadConfiguration();
    void _saveConfiguration() const;

    QTimer _timer;
    QProcess _localServerProcess;
    QNetworkAccessManager _networkManager;
    QPointer<QNetworkReply> _reply;
    QQueue<int> _telemetryQueue;
    QHash<Vehicle*, SampleTimes> _sampleTimes;
    bool _enabled = false;
    bool _serverReachable = false;
    QString _serverUrl = QStringLiteral("http://127.0.0.1:8088");
    QString _apiKey;
    QString _lastError;
    QString _lastTelemetryUtc;
};
