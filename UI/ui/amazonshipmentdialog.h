#ifndef AMAZONSHIPMENTDIALOG_H
#define AMAZONSHIPMENTDIALOG_H

#include <QDialog>
#include <QJsonObject>
#include <QProcess>

class QLabel;
class QPlainTextEdit;
class QPushButton;

class AmazonShipmentDialog : public QDialog
{
    Q_OBJECT

public:
    explicit AmazonShipmentDialog(const QString &python, const QString &root, const QString &scan,
                                  const QString &mode, const QString &store, QWidget *parent = nullptr);
    ~AmazonShipmentDialog() override;
    QString archivedScanPath() const;

signals:
    void resultReady(const QString &path);

protected:
    void reject() override;

private:
    enum class Stage { Ready, Running, AwaitingConfirmation, AuthRequired, Completed, NeedsReview, Failed };

    void start();
    void readResult();
    void stop();
    void openZiNiao();
    void collectOutput();
    void collectErrors();
    void handleLine(const QByteArray &line);
    void handleEvent(const QJsonObject &event);
    void finish(int exitCode, QProcess::ExitStatus status);
    void refreshActions();
    void setStatus(const QString &text);
    void appendLog(const QString &text);

    const QString python_;
    const QString root_;
    const QString scan_;
    const QString mode_;
    const QString store_;
    QProcess process_;
    QByteArray stdoutBuffer_;
    QString batchId_;
    QString archivedScan_;
    QString loginClient_;
    Stage stage_ = Stage::Ready;
    bool stopRequested_ = false;
    QLabel *status_;
    QPlainTextEdit *log_;
    QPushButton *startButton_;
    QPushButton *readButton_;
    QPushButton *loginButton_;
    QPushButton *stopButton_;
    QPushButton *closeButton_;
};

#endif
