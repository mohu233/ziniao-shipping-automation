#ifndef WORKBENCHCONFIGDIALOG_H
#define WORKBENCHCONFIGDIALOG_H

#include <QDialog>
#include <QJsonObject>
#include <QVector>

class QFormLayout;
class QLabel;
class QLineEdit;

class WorkbenchConfigDialog : public QDialog
{
    Q_OBJECT

public:
    static QJsonObject readConfiguration(const QString &python, const QString &root);
    WorkbenchConfigDialog(const QString &python, const QString &root, const QJsonObject &configuration,
                          QWidget *parent = nullptr);
    QJsonObject configuration() const;

private:
    struct Field {
        QString section;
        QString key;
        QLineEdit *edit;
    };

    void addField(QFormLayout *form, const QString &section, const QString &key, const QString &label,
                  bool secret = false, bool executable = false);
    void save();

    QString python_;
    QString root_;
    QJsonObject configuration_;
    QVector<Field> fields_;
    QLabel *status_;
};

#endif
