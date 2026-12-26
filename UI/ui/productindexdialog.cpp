#include "productindexdialog.h"
#include "pythonruntime.h"
#include "workbenchconfigdialog.h"

#include <QDir>
#include <QFile>
#include <QHeaderView>
#include <QHBoxLayout>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QLabel>
#include <QPushButton>
#include <QTableWidget>
#include <QVBoxLayout>

ProductIndexDialog::ProductIndexDialog(const QString &python, const QString &root, const QString &index,
                                       QWidget *parent)
    : QDialog(parent)
    , python_(python)
    , root_(root)
    , index_(index)
{
    setWindowTitle(tr("产品索引表"));
    resize(980, 550);

    auto *layout = new QVBoxLayout(this);
    auto *path = new QLabel(QDir::toNativeSeparators(index_));
    path->setTextFormat(Qt::PlainText);
    path->setTextInteractionFlags(Qt::TextSelectableByMouse);
    path->setWordWrap(true);
    layout->addWidget(path);

    status_ = new QLabel;
    status_->setObjectName(QStringLiteral("productIndexStatus"));
    status_->setTextFormat(Qt::PlainText);
    status_->setTextInteractionFlags(Qt::TextSelectableByMouse);
    status_->setWordWrap(true);
    layout->addWidget(status_);

    table_ = new QTableWidget;
    table_->setObjectName(QStringLiteral("productIndexTable"));
    table_->setEditTriggers(QAbstractItemView::NoEditTriggers);
    table_->setAlternatingRowColors(true);
    table_->verticalHeader()->hide();
    table_->horizontalHeader()->setSectionResizeMode(QHeaderView::ResizeToContents);
    table_->horizontalHeader()->setResizeContentsPrecision(80);
    layout->addWidget(table_, 1);

    auto *buttons = new QHBoxLayout;
    readButton_ = new QPushButton(tr("重新读取"));
    refreshButton_ = new QPushButton(tr("从领星更新"));
    configButton_ = new QPushButton(tr("配置领星…"));
    auto *closeButton = new QPushButton(tr("关闭"));
    for (auto *button : {readButton_, refreshButton_, configButton_, closeButton})
        button->setAutoDefault(false);
    refreshButton_->setObjectName(QStringLiteral("refreshLingxingIndexButton"));
    refreshButton_->setToolTip(tr("使用已保存的领星网页账号获取 SKU、ASIN 和 FNSKU。"));
    buttons->addWidget(readButton_);
    buttons->addWidget(refreshButton_);
    buttons->addWidget(configButton_);
    buttons->addStretch(1);
    buttons->addWidget(closeButton);
    layout->addLayout(buttons);

    connect(readButton_, &QPushButton::clicked, this, [this] { run(false); });
    connect(refreshButton_, &QPushButton::clicked, this, [this] { run(true); });
    connect(configButton_, &QPushButton::clicked, this, [this] {
        WorkbenchConfigDialog dialog(python_, root_, WorkbenchConfigDialog::readConfiguration(python_, root_), this);
        dialog.exec();
    });
    connect(closeButton, &QPushButton::clicked, this, &QDialog::reject);
    connect(&process_, &QProcess::readyReadStandardError, this, &ProductIndexDialog::collectProgress);
    connect(&process_, &QProcess::finished, this, &ProductIndexDialog::finished);
    connect(&process_, &QProcess::errorOccurred, this, [this](QProcess::ProcessError error) {
        if (error == QProcess::FailedToStart)
            finished(1, QProcess::CrashExit);
    });
    run(false);
}

ProductIndexDialog::~ProductIndexDialog()
{
    process_.disconnect(this);
    if (process_.state() != QProcess::NotRunning) {
        process_.kill();
        process_.waitForFinished(1000);
    }
}

void ProductIndexDialog::reject()
{
    if (process_.state() == QProcess::NotRunning)
        QDialog::reject();
    else
        status_->setText(tr("正在处理索引，请等待本次操作完成。"));
}

void ProductIndexDialog::setBusy(bool busy)
{
    readButton_->setEnabled(!busy);
    refreshButton_->setEnabled(!busy);
    configButton_->setEnabled(!busy);
}

void ProductIndexDialog::run(bool refresh)
{
    if (process_.state() != QProcess::NotRunning)
        return;
    if (python_.isEmpty() || root_.isEmpty() || index_.isEmpty()) {
        status_->setText(tr("请选择业务目录、Python 程序和产品索引表。"));
        return;
    }

    if (!scratch_.isValid()) {
        status_->setText(tr("无法准备产品索引程序。"));
        return;
    }
    for (const QString &name : {QStringLiteral("lingxing_index.py"), QStringLiteral("lingxing_web_inventory.py")}) {
        const QString path = scratch_.filePath(name);
        if (!QFile::exists(path) && !QFile::copy(QStringLiteral(":/app/") + name, path)) {
            status_->setText(tr("无法准备产品索引程序。"));
            return;
        }
    }

    refreshing_ = refresh;
    processMessages_.clear();
    setBusy(true);
    status_->setText(refreshing_ ? tr("正在准备领星网页登录。") : tr("正在读取产品索引。"));
    process_.setWorkingDirectory(root_);
    const QString worker = scratch_.filePath(QStringLiteral("lingxing_index.py"));
    process_.start(python_, pythonCommand({worker, refreshing_ ? QStringLiteral("refresh") : QStringLiteral("preview"),
                                          QStringLiteral("--request"), QStringLiteral("-")}));
    process_.write(QJsonDocument(QJsonObject{{QStringLiteral("root"), root_}, {QStringLiteral("index"), index_}})
                       .toJson(QJsonDocument::Compact));
    process_.closeWriteChannel();
}

void ProductIndexDialog::collectProgress()
{
    const QByteArray prefix("INDEX_STATUS ");
    processMessages_.append(process_.readAllStandardError());
    qsizetype end;
    while ((end = processMessages_.indexOf('\n')) >= 0) {
        const QByteArray line = processMessages_.first(end);
        processMessages_.remove(0, end + 1);
        if (refreshing_ && line.startsWith(prefix))
            status_->setText(QString::fromUtf8(line.sliced(prefix.size()).trimmed()));
    }
}

void ProductIndexDialog::finished(int exitCode, QProcess::ExitStatus state)
{
    setBusy(false);
    const QJsonObject result = QJsonDocument::fromJson(process_.readAllStandardOutput()).object();
    if (exitCode != 0 || state != QProcess::NormalExit || !result.value(QStringLiteral("ok")).toBool()) {
        const QString error = result.value(QStringLiteral("error")).toString();
        status_->setText(error.isEmpty() ? tr("索引处理失败。请检查工作环境和领星配置。") : error);
        return;
    }

    QStringList headerLabels;
    for (const QJsonValue &header : result.value(QStringLiteral("headers")).toArray())
        headerLabels.append(header.toString());
    const QJsonArray rows = result.value(QStringLiteral("rows")).toArray();
    table_->setUpdatesEnabled(false);
    table_->clear();
    table_->setColumnCount(headerLabels.size());
    table_->setHorizontalHeaderLabels(headerLabels);
    table_->setRowCount(rows.size());
    for (int row = 0; row < rows.size(); ++row) {
        const QJsonArray cells = rows.at(row).toArray();
        const int count = qMin(cells.size(), headerLabels.size());
        for (int column = 0; column < count; ++column)
            table_->setItem(row, column, new QTableWidgetItem(cells.at(column).toVariant().toString()));
    }
    table_->setUpdatesEnabled(true);

    QString summary = tr("索引共 %1 行，当前显示 %2 行。")
                          .arg(result.value(QStringLiteral("row_count")).toInt()).arg(rows.size());
    if (refreshing_) {
        summary += tr("更新 %1 行，新增 %2 行。")
                       .arg(result.value(QStringLiteral("updated")).toInt())
                       .arg(result.value(QStringLiteral("added")).toInt());
        const QString backup = result.value(QStringLiteral("backup")).toString();
        if (!backup.isEmpty())
            summary += tr("原表备份保存在 %1。").arg(QDir::toNativeSeparators(backup));
        if (result.value(QStringLiteral("updated")).toInt() || result.value(QStringLiteral("added")).toInt())
            emit indexUpdated();
    }
    const QJsonArray warnings = result.value(QStringLiteral("warnings")).toArray();
    const int visibleWarnings = qMin<qsizetype>(warnings.size(), 8);
    for (int i = 0; i < visibleWarnings; ++i)
        summary += QStringLiteral("\n") + warnings.at(i).toString();
    if (warnings.size() > visibleWarnings)
        summary += tr("\n另有 %1 条提示，可按 SKU 逐票复核。").arg(warnings.size() - visibleWarnings);
    status_->setText(summary);
}
