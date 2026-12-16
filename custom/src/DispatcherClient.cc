#include "DispatcherClient.h"

#include <cmath>

#include <QtCore/QApplicationStatic>
#include <QtCore/QCoreApplication>
#include <QtCore/QDateTime>
#include <QtCore/QDir>
#include <QtCore/QFileInfo>
#include <QtCore/QJsonDocument>
#include <QtCore/QJsonObject>
#include <QtCore/QSettings>
#include <QtCore/QStandardPaths>
#include <QtCore/QUrl>
#include <QtNetwork/QNetworkReply>
#include <QtNetwork/QNetworkRequest>
#include <QtPositioning/QGeoCoordinate>

#include "BatteryFactGroupListModel.h"
#include "CargoBayController.h"
#include "MAVLinkLib.h"
#include "QmlObjectListModel.h"
#include "Vehicle/MultiVehicleManager.h"
#include "Vehicle/Vehicle.h"
#include "Vehicle/VehicleLinkManager.h"

namespace {
constexpr char SETTINGS_GROUP[] = "FlyCam/Dispatcher";
constexpr char ENABLED_KEY[] = "enabled";
constexpr char SERVER_URL_KEY[] = "serverUrl";
constexpr char API_KEY[] = "apiKey";
constexpr int TELEMETRY_INTERVAL_MS = 1000;
constexpr int SAMPLE_TIMEOUT_MS = 5000;
constexpr int REQUEST_TIMEOUT_MS = 4000;
constexpr int LOCAL_SERVER_PORT = 8088;
#ifdef Q_OS_WIN
constexpr char BUNDLED_SERVER_EXECUTABLE[] = "FlyCam-Dispatcher-Server.exe";
#else
constexpr char BUNDLED_SERVER_EXECUTABLE[] = "FlyCam-Dispatcher-Server";
#endif

bool fresh(const QElapsedTimer& timer)
{
    return timer.isValid() && timer.elapsed() < SAMPLE_TIMEOUT_MS;
}

QUrl dispatcherEndpoint(const QString& base, const QString& suffix)
{
    const QUrl url(base.trimmed(), QUrl::StrictMode);
    if (!url.isValid() || url.host().isEmpty() || url.authority().contains(QLatin1Char('@'))
        || url.hasQuery() || url.hasFragment() || url.port() == 0
        || (url.scheme() != QStringLiteral("http") && url.scheme() != QStringLiteral("https"))) {
        return {};
    }

    QString prefix = url.toString(QUrl::FullyEncoded);
    while (prefix.endsWith(QLatin1Char('/'))) {
        prefix.chop(1);
    }
    return QUrl(prefix + suffix, QUrl::StrictMode);
}
}

Q_APPLICATION_STATIC(DispatcherClient, _dispatcherClientInstance);

DispatcherClient::DispatcherClient(QObject* parent)
    : QObject(parent)
{
    _loadConfiguration();
    _startBundledLocalServer();

    _timer.setInterval(TELEMETRY_INTERVAL_MS);
    _timer.setSingleShot(false);
    (void) connect(&_timer, &QTimer::timeout, this, &DispatcherClient::_sendTelemetry);
    (void) connect(CargoBayController::instance(),
                   &CargoBayController::auditEventRecorded,
                   this,
                   &DispatcherClient::_sendEvent);

    MultiVehicleManager* manager = MultiVehicleManager::instance();
    for (int i = 0; i < manager->vehicles()->count(); ++i) {
        _watchVehicle(qobject_cast<Vehicle*>(manager->vehicles()->get(i)));
    }
    (void) connect(manager, &MultiVehicleManager::vehicleAdded, this, [this](Vehicle* vehicle) {
        _watchVehicle(vehicle);
        emit vehicleCountChanged();
        emit connectionStateChanged();
        if (_enabled) {
            _sendTelemetry();
        }
    });
    (void) connect(manager, &MultiVehicleManager::vehicleRemoved, this, [this](Vehicle* vehicle) {
        if (vehicle) {
            _sampleTimes.remove(vehicle);
            _telemetryQueue.removeAll(vehicle->id());
        }
        emit vehicleCountChanged();
        emit connectionStateChanged();
    });

    if (_enabled) {
        _timer.start();
    }
}

DispatcherClient::~DispatcherClient()
{
    _cancelTelemetry();
    _stopBundledLocalServer();
}

DispatcherClient* DispatcherClient::instance()
{
    return _dispatcherClientInstance();
}

QString DispatcherClient::statusText() const
{
    if (!_enabled) {
        return tr("Диспетчеризация выключена");
    }
    if (connectedVehicleCount() == 0) {
        return tr("Диспетчер: ожидание БПЛА");
    }
    if (!_lastError.isEmpty()) {
        return tr("Диспетчер: %1").arg(_lastError);
    }
    if (_serverReachable) {
        return tr("Диспетчер: сервер доступен");
    }
    return tr("Диспетчер: проверка соединения");
}

int DispatcherClient::connectedVehicleCount() const
{
    return MultiVehicleManager::instance()->vehicles()->count();
}

void DispatcherClient::setEnabled(bool enabled)
{
    if (_enabled == enabled) {
        return;
    }
    _enabled = enabled;
    _saveConfiguration();

    if (_enabled) {
        _timer.start();
        _sendTelemetry();
    } else {
        _timer.stop();
        _cancelTelemetry();
        _setConnectionState(false);
    }

    emit configurationChanged();
    emit connectionStateChanged();
}

void DispatcherClient::setServerUrl(const QString& serverUrl)
{
    QString normalizedUrl = serverUrl.trimmed();
    while (normalizedUrl.endsWith('/')) {
        normalizedUrl.chop(1);
    }
    if (_serverUrl == normalizedUrl) {
        return;
    }
    const bool wasUsingBundledLocalServer = _usesBundledLocalServer();
    _cancelTelemetry();
    _serverUrl = normalizedUrl;
    if (wasUsingBundledLocalServer && !_usesBundledLocalServer()) {
        _stopBundledLocalServer();
    } else if (!wasUsingBundledLocalServer && _usesBundledLocalServer()) {
        _startBundledLocalServer();
    }
    _saveConfiguration();
    _setConnectionState(false);
    emit configurationChanged();
}

void DispatcherClient::setApiKey(const QString& apiKey)
{
    if (_apiKey == apiKey) {
        return;
    }
    _cancelTelemetry();
    _apiKey = apiKey;
    _saveConfiguration();
    _setConnectionState(false);
    emit configurationChanged();
}

void DispatcherClient::sendNow()
{
    _sendTelemetry();
}

QString DispatcherClient::dashboardUrl(const QString& serverUrl, bool monitor) const
{
    const QUrl url = dispatcherEndpoint(serverUrl, monitor ? QStringLiteral("/monitor") : QStringLiteral("/"));
    return url.toString(QUrl::FullyEncoded);
}

bool DispatcherClient::_usesBundledLocalServer() const
{
    const QUrl serverUrl = dispatcherEndpoint(_serverUrl, QStringLiteral("/"));
    const QString host = serverUrl.host();
    const bool loopbackHost = (host.compare(QStringLiteral("127.0.0.1"), Qt::CaseInsensitive) == 0)
        || (host.compare(QStringLiteral("localhost"), Qt::CaseInsensitive) == 0)
        || (host == QStringLiteral("::1"));
    return serverUrl.isValid() && (serverUrl.scheme() == QStringLiteral("http")) && loopbackHost
        && (serverUrl.port(80) == LOCAL_SERVER_PORT);
}

void DispatcherClient::_startBundledLocalServer()
{
    if (!_usesBundledLocalServer() || (_localServerProcess.state() != QProcess::NotRunning)) {
        return;
    }

    const QString executablePath = QDir(QCoreApplication::applicationDirPath())
                                       .filePath(QString::fromLatin1(BUNDLED_SERVER_EXECUTABLE));
    const QFileInfo executableInfo(executablePath);
    if (!executableInfo.isFile()) {
        return;
    }

    const QString applicationDataPath = QStandardPaths::writableLocation(QStandardPaths::AppLocalDataLocation);
    if (applicationDataPath.isEmpty()) {
        return;
    }
    const QString dispatcherDataPath = QDir(applicationDataPath).filePath(QStringLiteral("dispatcher"));
    if (!QDir().mkpath(dispatcherDataPath)) {
        return;
    }

    _localServerProcess.setProgram(executableInfo.absoluteFilePath());
    _localServerProcess.setWorkingDirectory(executableInfo.absolutePath());
    _localServerProcess.setArguments({
        QStringLiteral("--host"),
        QStringLiteral("127.0.0.1"),
        QStringLiteral("--port"),
        QString::number(LOCAL_SERVER_PORT),
        QStringLiteral("--db"),
        QDir(dispatcherDataPath).filePath(QStringLiteral("flycam-dispatcher.sqlite3")),
    });
    _localServerProcess.start();
}

void DispatcherClient::_stopBundledLocalServer()
{
    if (_localServerProcess.state() == QProcess::NotRunning) {
        return;
    }

    _localServerProcess.terminate();
    if (!_localServerProcess.waitForFinished(500)) {
        _localServerProcess.kill();
        (void) _localServerProcess.waitForFinished(500);
    }
}

void DispatcherClient::_watchVehicle(Vehicle* vehicle)
{
    if (!vehicle || _sampleTimes.contains(vehicle)) {
        return;
    }
    _sampleTimes.insert(vehicle, SampleTimes{});
    if (auto* links = vehicle->vehicleLinkManager()) {
        (void) connect(links, &VehicleLinkManager::communicationLostChanged, this, [this, vehicle](bool lost) {
            auto times = _sampleTimes.find(vehicle);
            if (lost && times != _sampleTimes.end()) {
                times->contact.invalidate();
                times->heartbeat.invalidate();
                times->flightState.invalidate();
                times->position.invalidate();
                times->groundSpeed.invalidate();
                times->relativeAltitude.invalidate();
                times->battery.invalidate();
            }
        });
    }

    // Unchanged coordinates can be fresh on a stationary vehicle, while some Facts start at zero.
    // Date the actual messages, following Vehicle's precedence for position and altitude sources.
    (void) connect(vehicle, &Vehicle::mavlinkMessageReceived, this, [this, vehicle](const mavlink_message_t& msg) {
        auto times = _sampleTimes.find(vehicle);
        if (times == _sampleTimes.end() || msg.sysid != vehicle->id() || msg.msgid == MAVLINK_MSG_ID_RADIO_STATUS) {
            return;
        }
        if (msg.msgid == MAVLINK_MSG_ID_BATTERY_STATUS) {
            times->battery.start();
        }
        if (msg.compid != vehicle->defaultComponentId()) {
            return;
        }
        times->contact.start();
        switch (msg.msgid) {
        case MAVLINK_MSG_ID_HEARTBEAT:
            times->heartbeat.start();
            break;
        case MAVLINK_MSG_ID_EXTENDED_SYS_STATE: {
            const auto state = mavlink_msg_extended_sys_state_get_landed_state(&msg);
            if (state == MAV_LANDED_STATE_ON_GROUND || state == MAV_LANDED_STATE_IN_AIR
                || state == MAV_LANDED_STATE_TAKEOFF || state == MAV_LANDED_STATE_LANDING) {
                times->flightState.start();
            } else {
                times->flightState.invalidate();
            }
            break;
        }
        case MAVLINK_MSG_ID_GLOBAL_POSITION_INT:
            if (!times->usesAltitudeMessage) {
                times->relativeAltitude.start();
            }
            if (mavlink_msg_global_position_int_get_lat(&msg) || mavlink_msg_global_position_int_get_lon(&msg)) {
                times->usesGlobalPosition = true;
                times->position.start();
            } else {
                times->position.invalidate();
            }
            break;
        case MAVLINK_MSG_ID_GPS_RAW_INT:
            if (!times->usesGlobalPosition) {
                if (mavlink_msg_gps_raw_int_get_fix_type(&msg) >= GPS_FIX_TYPE_3D_FIX) {
                    times->position.start();
                } else {
                    times->position.invalidate();
                }
            }
            break;
        case MAVLINK_MSG_ID_ALTITUDE:
            times->usesAltitudeMessage = true;
            times->relativeAltitude.start();
            break;
        case MAVLINK_MSG_ID_VFR_HUD:
            if (std::isfinite(mavlink_msg_vfr_hud_get_groundspeed(&msg))) {
                times->groundSpeed.start();
            } else {
                times->groundSpeed.invalidate();
            }
            break;
        case MAVLINK_MSG_ID_HIGH_LATENCY:
        case MAVLINK_MSG_ID_HIGH_LATENCY2:
            times->position.start();
            times->groundSpeed.start();
            times->battery.start();
            times->relativeAltitude.invalidate();
            break;
        default:
            break;
        }
    });
}

void DispatcherClient::_cancelTelemetry()
{
    _telemetryQueue.clear();
    if (_reply) {
        (void) disconnect(_reply.data(), &QNetworkReply::finished, this, &DispatcherClient::_handleReply);
        _reply->abort();
        _reply->deleteLater();
        _reply = nullptr;
    }
    _lastTelemetryUtc.clear();
}

void DispatcherClient::_sendTelemetry()
{
    if (!_enabled || _reply) {
        return;
    }

    _telemetryQueue.clear();
    QmlObjectListModel* vehicles = MultiVehicleManager::instance()->vehicles();
    for (int index = 0; index < vehicles->count(); ++index) {
        auto* vehicle = qobject_cast<Vehicle*>(vehicles->get(index));
        if (vehicle) {
            _telemetryQueue.enqueue(vehicle->id());
        }
    }

    _sendNextTelemetry();
}

QJsonObject DispatcherClient::_telemetryForVehicle(Vehicle* vehicle) const
{
    if (!vehicle) {
        return {};
    }

    const auto* links = vehicle->vehicleLinkManager();
    const bool linkLost = !links || links->communicationLost();
    QJsonObject telemetry {
        {QStringLiteral("timestampUtc"), QDateTime::currentDateTimeUtc().toString(Qt::ISODateWithMs)},
        {QStringLiteral("vehicleId"), vehicle->id()},
        {QStringLiteral("linkLost"), linkLost},
    };
    if (linkLost) {
        return telemetry;
    }

    const auto times = _sampleTimes.constFind(vehicle);
    if (times == _sampleTimes.cend() || !fresh(times->contact)) {
        return {};
    }
    if (fresh(times->heartbeat)) {
        telemetry.insert(QStringLiteral("flightMode"), vehicle->flightMode());
        telemetry.insert(QStringLiteral("armed"), vehicle->armed());
    }
    if (fresh(times->flightState)) {
        telemetry.insert(QStringLiteral("flying"), vehicle->flying());
    }
    const double loss = vehicle->mavlinkLossPercent();
    if (vehicle->mavlinkReceivedCount() > 0 && loss >= 0.0 && loss <= 100.0) {
        telemetry.insert(QStringLiteral("mavlinkLossPercent"), loss);
    }

    if (vehicle == MultiVehicleManager::instance()->activeVehicle()) {
        telemetry.insert(QStringLiteral("activeVehicle"), true);
        telemetry.insert(QStringLiteral("cargoCommandedOpen"), CargoBayController::instance()->commandedOpen());
        telemetry.insert(QStringLiteral("cargoCommandedStateKnown"),
                         CargoBayController::instance()->commandedStateKnown());
        telemetry.insert(QStringLiteral("cargoFeedbackAvailable"), CargoBayController::instance()->feedbackAvailable());
        telemetry.insert(QStringLiteral("cargoStatus"), CargoBayController::instance()->statusText());
    }

    const QGeoCoordinate coordinate = vehicle->coordinate();
    if (fresh(times->position) && coordinate.isValid()
        && (coordinate.latitude() != 0.0 || coordinate.longitude() != 0.0)) {
        telemetry.insert(QStringLiteral("latitude"), coordinate.latitude());
        telemetry.insert(QStringLiteral("longitude"), coordinate.longitude());
        if (std::isfinite(coordinate.altitude())) {
            telemetry.insert(QStringLiteral("altitude"), coordinate.altitude());
        }
    }
    const double relativeAltitude = vehicle->altitudeRelative()->rawValue().toDouble();
    if (fresh(times->relativeAltitude) && std::isfinite(relativeAltitude)) {
        telemetry.insert(QStringLiteral("relativeAltitude"), relativeAltitude);
    }
    const double speed = vehicle->groundSpeed()->rawValue().toDouble();
    if (fresh(times->groundSpeed) && std::isfinite(speed) && speed >= 0.0) {
        telemetry.insert(QStringLiteral("groundSpeed"), speed);
    }
    // Avoid representing an arbitrary battery as the entire energy system.
    auto* batteries = vehicle->batteries();
    if (fresh(times->battery) && batteries && batteries->count() == 1) {
        auto* battery = qobject_cast<BatteryFactGroup*>(batteries->get(0));
        if (battery) {
            const double percent = battery->percentRemaining()->rawValue().toDouble();
            if (percent >= 0.0 && percent <= 100.0) {
                telemetry.insert(QStringLiteral("batteryPercent"), percent);
            }
        }
    }

    return telemetry;
}

void DispatcherClient::_sendNextTelemetry()
{
    if (!_enabled || _reply || _telemetryQueue.isEmpty()) {
        return;
    }

    const QUrl endpoint = dispatcherEndpoint(_serverUrl, QStringLiteral("/api/v1/telemetry"));
    if (!endpoint.isValid()) {
        _setConnectionState(false, tr("некорректный адрес сервера"));
        _telemetryQueue.clear();
        return;
    }

    // Sample at dispatch, not at queue creation: an earlier vehicle can take seconds to upload.
    QJsonObject telemetry;
    while (!_telemetryQueue.isEmpty() && telemetry.isEmpty()) {
        telemetry = _telemetryForVehicle(MultiVehicleManager::instance()->getVehicleById(_telemetryQueue.dequeue()));
    }
    if (telemetry.isEmpty()) {
        return;
    }

    QNetworkRequest request(endpoint);
    request.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::SameOriginRedirectPolicy);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setHeader(QNetworkRequest::UserAgentHeader, QStringLiteral("FlyCam-Delivery/1.0"));
    request.setTransferTimeout(REQUEST_TIMEOUT_MS);
    if (!_apiKey.isEmpty()) {
        request.setRawHeader("X-API-Key", _apiKey.toUtf8());
    }

    _reply = _networkManager.post(request, QJsonDocument(telemetry).toJson(QJsonDocument::Compact));
    (void) connect(_reply, &QNetworkReply::finished, this, &DispatcherClient::_handleReply);
}

void DispatcherClient::_handleReply()
{
    if (!_reply) {
        return;
    }

    const int statusCode = _reply->attribute(QNetworkRequest::HttpStatusCodeAttribute).toInt();
    const bool success = (_reply->error() == QNetworkReply::NoError) && (statusCode >= 200) && (statusCode < 300);
    const QString errorText = success ? QString() : (_reply->error() == QNetworkReply::NoError
                                                          ? tr("HTTP %1").arg(statusCode)
                                                          : _reply->errorString());
    _reply->deleteLater();
    _reply = nullptr;

    if (!success) {
        _telemetryQueue.clear();
        _setConnectionState(false, errorText);
        return;
    }

    _lastTelemetryUtc = QDateTime::currentDateTimeUtc().toString(Qt::ISODateWithMs);
    _setConnectionState(true);
    _sendNextTelemetry();
}

void DispatcherClient::_sendEvent(const QJsonObject& event)
{
    if (!_enabled) {
        return;
    }

    const QUrl endpoint = dispatcherEndpoint(_serverUrl, QStringLiteral("/api/v1/events"));
    if (!endpoint.isValid()) {
        return;
    }

    QNetworkRequest request(endpoint);
    request.setAttribute(QNetworkRequest::RedirectPolicyAttribute, QNetworkRequest::SameOriginRedirectPolicy);
    request.setHeader(QNetworkRequest::ContentTypeHeader, QStringLiteral("application/json"));
    request.setHeader(QNetworkRequest::UserAgentHeader, QStringLiteral("FlyCam-Delivery/1.0"));
    request.setTransferTimeout(REQUEST_TIMEOUT_MS);
    if (!_apiKey.isEmpty()) {
        request.setRawHeader("X-API-Key", _apiKey.toUtf8());
    }

    QNetworkReply* eventReply = _networkManager.post(request, QJsonDocument(event).toJson(QJsonDocument::Compact));
    (void) connect(eventReply, &QNetworkReply::finished, eventReply, &QNetworkReply::deleteLater);
}

void DispatcherClient::_setConnectionState(bool reachable, const QString& errorText)
{
    if ((_serverReachable == reachable) && (_lastError == errorText)) {
        return;
    }
    _serverReachable = reachable;
    _lastError = errorText;
    emit connectionStateChanged();
}

void DispatcherClient::_loadConfiguration()
{
    QSettings settings;
    settings.beginGroup(QString::fromLatin1(SETTINGS_GROUP));
    _enabled = settings.value(QString::fromLatin1(ENABLED_KEY), false).toBool();
    _serverUrl = settings.value(QString::fromLatin1(SERVER_URL_KEY), _serverUrl).toString();
    _apiKey = settings.value(QString::fromLatin1(API_KEY), QString()).toString();
    settings.endGroup();
}

void DispatcherClient::_saveConfiguration() const
{
    QSettings settings;
    settings.beginGroup(QString::fromLatin1(SETTINGS_GROUP));
    settings.setValue(QString::fromLatin1(ENABLED_KEY), _enabled);
    settings.setValue(QString::fromLatin1(SERVER_URL_KEY), _serverUrl);
    settings.setValue(QString::fromLatin1(API_KEY), _apiKey);
    settings.endGroup();
}
