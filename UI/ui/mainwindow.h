#ifndef MAINWINDOW_H
#define MAINWINDOW_H

#include <QMainWindow>
#include <QProcess>
#include <QStringList>
#include <QTemporaryDir>
#include <QVector>

QT_BEGIN_NAMESPACE
namespace Ui {
class MainWindow;
}
QT_END_NAMESPACE

class MainWindow : public QMainWindow
{
    Q_OBJECT

public:
    explicit MainWindow(QWidget *parent = nullptr);
    ~MainWindow() override;

private:
    enum class Page { Workbench, Guide, Settings };
    enum class Operation { Idle, Validate, CheckEnvironment };
    enum class Validation { Pending, Running, Passed, Failed, Stopped };

    void showPage(Page page);
    void showStage(int index);
    void refreshBatch();
    void refreshArtifacts();
    void refreshActions();
    void resetBatch();
    bool confirmReset();
    QString pickFile(const QString &caption, const QString &filter);

    void selectScanWorkbook();
    void setScanWorkbook(const QString &path, bool demo);
    void invalidateValidation();
    void syncCustomsContext();
    void runAmazonShipment();
    void selectArtifact();
    void openArtifact();
    void removeArtifact();

    QString pythonProgram() const;
    QString projectDirectory() const;
    QString productIndexPath(const QString &setting) const;
    void saveEnvironmentSettings();
    void openProductIndex();
    void validate(bool demo);
    void checkEnvironment();
    void configureAccounts();
    void startProcess(Operation operation, const QStringList &arguments);
    void collectProcessOutput();
    void finishProcess(int exitCode, QProcess::ExitStatus exitStatus);
    void stopValidation();

    Ui::MainWindow *ui;
    QVector<QStringList> attachments_;
    QTemporaryDir demoDirectory_;
    QProcess process_;
    QByteArray processOutput_;
    Operation operation_ = Operation::Idle;
    Validation validation_ = Validation::Pending;
    QString validationSummary_;
    bool demoBatch_ = false;
    bool stopRequested_ = false;
};

#endif // MAINWINDOW_H
