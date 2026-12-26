#ifndef CUSTOMSPAGE_H
#define CUSTOMSPAGE_H

#include <QJsonArray>
#include <QJsonObject>
#include <QProcess>
#include <QTemporaryDir>
#include <QWidget>

class QCheckBox;
class QLabel;
class QLineEdit;
class QPushButton;
class QTableWidget;
class QTabWidget;

class CustomsPage : public QWidget
{
    Q_OBJECT

public:
    explicit CustomsPage(QWidget *parent = nullptr);
    ~CustomsPage() override;
    void setContext(const QString &python, const QString &root, const QString &scan,
                    const QString &mode, const QString &amazon, const QString &defaultIndex);
    void invalidateIndex(const QString &index);
    void setAvailable(bool available);
    bool busy() const;
    bool skipsCustoms() const;
    QString stageStatus() const;

signals:
    void scanRequested();
    void amazonSelected(const QString &path);
    void amazonAutomationRequested();
    void statusChanged();
    void busyChanged();

private:
    enum class Action { Idle, Inspect, Preview, Generate };

    void refreshControls();
    void clearInspection();
    void clearPreview();
    QJsonObject delivery() const;
    void start(Action action);
    void finish(int exitCode, QProcess::ExitStatus exitStatus);
    void setStatus(const QString &message);
    void showShipments(const QJsonObject &result);
    void showGroups(const QJsonObject &result);
    void showFiles(const QJsonObject &result);
    void showShipmentDetails();
    void showGroupDetails();
    void showDraftPreview();

    QString python_;
    QString root_;
    QString mode_;
    QString defaultIndex_;
    QString inspectionToken_;
    QString previewToken_;
    QString outputPath_;
    QString log_;
    QJsonArray shipments_;
    QJsonArray groups_;
    bool canPreview_ = false;
    bool available_ = true;
    Action action_ = Action::Idle;
    QTemporaryDir scratch_;
    QProcess process_;
    QLineEdit *scanPath_;
    QLineEdit *amazonPath_;
    QLineEdit *indexPath_;
    QLineEdit *outputParent_;
    QCheckBox *skipCustoms_;
    QPushButton *indexBookButton_;
    QWidget *paths_;
    QTabWidget *tabs_;
    QTableWidget *shipmentsTable_;
    QTableWidget *groupsTable_;
    QTableWidget *filesTable_;
    QLabel *status_;
    QPushButton *inspectButton_;
    QPushButton *previewButton_;
    QPushButton *generateButton_;
    QPushButton *indexDetailsButton_;
    QPushButton *groupDetailsButton_;
    QPushButton *draftPreviewButton_;
    QPushButton *openOutputButton_;
    QPushButton *logButton_;
};

#endif
