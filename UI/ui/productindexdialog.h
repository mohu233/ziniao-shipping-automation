#ifndef PRODUCTINDEXDIALOG_H
#define PRODUCTINDEXDIALOG_H

#include <QByteArray>
#include <QDialog>
#include <QProcess>
#include <QTemporaryDir>

class QLabel;
class QPushButton;
class QTableWidget;

class ProductIndexDialog : public QDialog
{
    Q_OBJECT

public:
    ProductIndexDialog(const QString &python, const QString &root, const QString &index, QWidget *parent = nullptr);
    ~ProductIndexDialog() override;

signals:
    void indexUpdated();

protected:
    void reject() override;

private:
    void run(bool refresh);
    void collectProgress();
    void finished(int exitCode, QProcess::ExitStatus status);
    void setBusy(bool busy);

    QString python_;
    QString root_;
    QString index_;
    QTemporaryDir scratch_;
    QProcess process_;
    QByteArray processMessages_;
    bool refreshing_ = false;
    QLabel *status_;
    QTableWidget *table_;
    QPushButton *readButton_;
    QPushButton *refreshButton_;
    QPushButton *configButton_;
};

#endif
