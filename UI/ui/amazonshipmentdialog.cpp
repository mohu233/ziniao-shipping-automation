#include "amazonshipmentdialog.h"

#include <QDir>
#include <QFileInfo>
#include <QFormLayout>
#include <QHBoxLayout>
#include <QJsonArray>
#include <QJsonDocument>
#include <QLabel>
#include <QMessageBox>
#include <QPlainTextEdit>
#include <QProcessEnvironment>
#include <QPushButton>
#include <QTextDocument>
#include <QVBoxLayout>

namespace {
const QByteArray eventPrefix = "@@qt001 ";

QStringList fbaNumbers(const QJsonObject &event)
{
    QStringList numbers;
    for (const auto &item : event.value(QStringLiteral("fbas")).toArray()) {
        if (!item.toString().isEmpty())
            numbers.append(item.toString());
    }
    return numbers;
}

QLabel *plainLabel(const QString &text, QWidget *parent = nullptr)
{
    auto *label = new QLabel(text, parent);
    label->setTextFormat(Qt::PlainText);
    label->setWordWrap(true);
    label->setTextInteractionFlags(Qt::TextSelectableByMouse);
    return label;
}
}

AmazonShipmentDialog::AmazonShipmentDialog(const QString &python, const QString &root, const QString &scan,
                                           const QString &mode, QWidget *parent)
    : QDialog(parent)
    , python_(python)
    , root_(root)
    , scan_(scan)
    , mode_(mode)
{
    setWindowTitle(tr("001 · 创建 Amazon 货件"));
    resize(760, 510);

    auto *layout = new QVBoxLayout(this);
    auto *summary = new QFormLayout;
    const QString configuredStore = qEnvironmentVariable("ZINIAO_STORE_NAME");
    const QString store = configuredStore.isEmpty() ? QStringLiteral("CH亚马逊-杭杭") : configuredStore;
    summary->addRow(tr("站点与店铺"), plainLabel(tr("美国站 · %1").arg(store)));
    summary->addRow(tr("运输方式"), plainLabel(mode_ == QStringLiteral("sea") ? tr("海运") : tr("空运")));
    summary->addRow(tr("扫码装箱表"), plainLabel(QDir::toNativeSeparators(scan_)));
    layout->addLayout(summary);

    status_ = plainLabel(tr("核对上面的发货资料后启动 001。脚本会重启紫鸟，并前往卖家平台准备货件。"));
    status_->setObjectName(QStringLiteral("amazonRunStatus"));
    layout->addWidget(status_);

    log_ = new QPlainTextEdit;
    log_->setObjectName(QStringLiteral("amazonRunLog"));
    log_->setReadOnly(true);
    log_->setPlaceholderText(tr("运行进度会显示在这里。"));
    log_->document()->setMaximumBlockCount(1200);
    layout->addWidget(log_, 1);

    auto *actions = new QHBoxLayout;
    startButton_ = new QPushButton(tr("启动 001"));
    readButton_ = new QPushButton(tr("读取 FBA 结果"));
    loginButton_ = new QPushButton(tr("打开紫鸟客户端"));
    stopButton_ = new QPushButton(tr("停止运行"));
    closeButton_ = new QPushButton(tr("关闭"));
    startButton_->setObjectName(QStringLiteral("amazonStartButton"));
    readButton_->setObjectName(QStringLiteral("amazonReadButton"));
    loginButton_->setObjectName(QStringLiteral("amazonLoginButton"));
    stopButton_->setObjectName(QStringLiteral("amazonStopButton"));
    closeButton_->setObjectName(QStringLiteral("amazonCloseButton"));
    for (auto *button : {startButton_, readButton_, loginButton_, stopButton_}) {
        button->setAutoDefault(false);
        actions->addWidget(button);
    }
    closeButton_->setAutoDefault(false);
    actions->addStretch(1);
    actions->addWidget(closeButton_);
    layout->addLayout(actions);

    connect(startButton_, &QPushButton::clicked, this, &AmazonShipmentDialog::start);
    connect(readButton_, &QPushButton::clicked, this, &AmazonShipmentDialog::readResult);
    connect(loginButton_, &QPushButton::clicked, this, &AmazonShipmentDialog::openZiNiao);
    connect(stopButton_, &QPushButton::clicked, this, &AmazonShipmentDialog::stop);
    connect(closeButton_, &QPushButton::clicked, this, &AmazonShipmentDialog::reject);
    connect(&process_, &QProcess::readyReadStandardOutput, this, &AmazonShipmentDialog::collectOutput);
    connect(&process_, &QProcess::readyReadStandardError, this, &AmazonShipmentDialog::collectErrors);
    connect(&process_, &QProcess::finished, this, &AmazonShipmentDialog::finish);
    connect(&process_, &QProcess::errorOccurred, this, [this](QProcess::ProcessError error) {
        if (error == QProcess::FailedToStart) {
            stage_ = Stage::Failed;
            setStatus(tr("无法启动 Python。请到工作环境检查 Python 路径。"));
            appendLog(process_.errorString());
        }
    });
    refreshActions();
}

AmazonShipmentDialog::~AmazonShipmentDialog()
{
    process_.disconnect(this);
    if (process_.state() != QProcess::NotRunning) {
        process_.kill();
        process_.waitForFinished(1000);
    }
}

QString AmazonShipmentDialog::archivedScanPath() const
{
    return archivedScan_;
}

void AmazonShipmentDialog::reject()
{
    if (process_.state() == QProcess::NotRunning)
        QDialog::reject();
    else
        setStatus(tr("001 仍在运行。可以切换到紫鸟查看，或点击「停止运行」。"));
}

void AmazonShipmentDialog::start()
{
    if (!startButton_->isEnabled())
        return;
    const QString script = QDir(root_).absoluteFilePath(QStringLiteral("001刷仓库.py"));
    if (python_.isEmpty() || !QFileInfo(script).isFile() || !QFileInfo(scan_).isFile()
        || (mode_ != QStringLiteral("sea") && mode_ != QStringLiteral("air"))) {
        setStatus(tr("请先检查工作环境中的 Python、刷仓库目录，以及本批的装箱表和运输方式。"));
        return;
    }

    batchId_.clear();
    archivedScan_.clear();
    loginClient_.clear();
    stdoutBuffer_.clear();
    log_->clear();
    stopRequested_ = false;
    stage_ = Stage::Running;
    setStatus(tr("正在启动 001 并打开目标店铺。"));
    QProcessEnvironment environment = QProcessEnvironment::systemEnvironment();
    environment.insert(QStringLiteral("PYTHONIOENCODING"), QStringLiteral("utf-8"));
    process_.setProcessEnvironment(environment);
    process_.setWorkingDirectory(root_);
    process_.start(python_, {QStringLiteral("-B"), QStringLiteral("-u"), QStringLiteral("-X"),
                             QStringLiteral("utf8"), script, QStringLiteral("--workbook"), scan_,
                             QStringLiteral("--mode"), mode_, QStringLiteral("--qt-events")});
    refreshActions();
}

void AmazonShipmentDialog::readResult()
{
    if (process_.state() == QProcess::Running && stage_ == Stage::AwaitingConfirmation) {
        if (process_.write("C\n") == 2) {
            stage_ = Stage::Running;
            setStatus(tr("正在等待新的 Amazon 货件号。请在紫鸟中完成分仓方案确认。"));
        } else {
            setStatus(tr("无法向 001 发送读取请求，请查看运行日志。"));
        }
    }
}

void AmazonShipmentDialog::stop()
{
    if (process_.state() == QProcess::NotRunning)
        return;
    const auto answer = QMessageBox::question(this, tr("停止本地 001"),
        tr("如果已经在 Amazon 确认发货，请核对卖家平台的货件后再启动下一次。是否停止本地运行？"),
        QMessageBox::Yes | QMessageBox::No, QMessageBox::No);
    if (answer != QMessageBox::Yes || process_.state() == QProcess::NotRunning)
        return;

    stopRequested_ = true;
    refreshActions();
    if (stage_ == Stage::AwaitingConfirmation && process_.write("N\n") == 2)
        setStatus(tr("正在结束本次运行。请在紫鸟里查看已准备的发货计划。"));
    else
        process_.kill();
}

void AmazonShipmentDialog::openZiNiao()
{
    if (!loginButton_->isEnabled())
        return;
    if (!QProcess::startDetached(loginClient_, {}, QFileInfo(loginClient_).absolutePath()))
        setStatus(tr("打开紫鸟失败。请手动打开客户端完成登录和验证。"));
    else
        setStatus(tr("请在紫鸟客户端完成登录和验证，回来点击「重新启动 001」。"));
}

void AmazonShipmentDialog::collectOutput()
{
    stdoutBuffer_.append(process_.readAllStandardOutput());
    qsizetype end = 0;
    while ((end = stdoutBuffer_.indexOf('\n')) >= 0) {
        const QByteArray line = stdoutBuffer_.left(end);
        stdoutBuffer_.remove(0, end + 1);
        handleLine(line);
    }
}

void AmazonShipmentDialog::collectErrors()
{
    const auto errors = QString::fromUtf8(process_.readAllStandardError()).trimmed();
    if (!errors.isEmpty())
        appendLog(errors);
}

void AmazonShipmentDialog::handleLine(const QByteArray &line)
{
    const auto prefix = line.indexOf(eventPrefix);
    if (prefix >= 0) {
        const auto event = QJsonDocument::fromJson(line.mid(prefix + eventPrefix.size())).object();
        if (!event.value(QStringLiteral("event")).toString().isEmpty()) {
            if (prefix > 0)
                appendLog(QString::fromUtf8(line.left(prefix)).trimmed());
            handleEvent(event);
            return;
        }
    }
    appendLog(QString::fromUtf8(line).trimmed());
}

void AmazonShipmentDialog::handleEvent(const QJsonObject &event)
{
    const QString type = event.value(QStringLiteral("event")).toString();
    const QString message = event.value(QStringLiteral("message")).toString();
    if (!message.isEmpty())
        appendLog(message);

    if (type == QStringLiteral("batch")) {
        batchId_ = event.value(QStringLiteral("batch_id")).toString();
        archivedScan_ = QDir::fromNativeSeparators(event.value(QStringLiteral("workbook")).toString());
    } else if (type == QStringLiteral("await_confirmation")) {
        stage_ = Stage::AwaitingConfirmation;
        const QString destination = event.value(QStringLiteral("destination")).toString();
        const QString instruction = tr("请在紫鸟的 Amazon 页面核对分仓和费用，确认发货后点击「读取 FBA 结果」。");
        setStatus(destination.isEmpty() ? instruction : tr("当前方案目的仓 %1。%2").arg(destination, instruction));
    } else if (type == QStringLiteral("result")) {
        const QString path = QDir::fromNativeSeparators(event.value(QStringLiteral("path")).toString());
        const QStringList fbas = fbaNumbers(event);
        if (batchId_.isEmpty() || batchId_ != event.value(QStringLiteral("batch_id")).toString()
            || !QDir::isAbsolutePath(path) || !QFileInfo(path).isFile() || fbas.isEmpty()) {
            stage_ = Stage::NeedsReview;
            setStatus(tr("001 报告已确认货件，当前结果未能与本批文件核验。请先检查 Amazon 货件和运行日志。"));
            return;
        }
        stage_ = Stage::Completed;
        setStatus(tr("已创建并导出新货件 %1。Amazon 结果表已带回工作台。").arg(fbas.join(QStringLiteral("、"))));
        emit resultReady(path);
    } else if (type == QStringLiteral("auth_required")) {
        stage_ = Stage::AuthRequired;
        loginClient_ = QDir::fromNativeSeparators(event.value(QStringLiteral("client_path")).toString());
        setStatus(tr("紫鸟需要重新登录或验证网络。完成验证后可以重新启动 001。"));
    } else if (type == QStringLiteral("confirmed_unlinked")) {
        stage_ = Stage::NeedsReview;
        setStatus(tr("Amazon 已确认货件 %1，结果未能关联本批。请查看日志核对结果。")
                      .arg(fbaNumbers(event).join(QStringLiteral("、"))));
    } else if (type == QStringLiteral("packing_warning") || type == QStringLiteral("await_exit")) {
        if (stage_ == Stage::Running || stage_ == Stage::AwaitingConfirmation) {
            stage_ = Stage::NeedsReview;
            setStatus(message.isEmpty() ? tr("001 已暂停。请查看运行日志和紫鸟页面。") : message);
        }
        if (process_.state() == QProcess::Running)
            process_.write("\n");
    }
}

void AmazonShipmentDialog::finish(int exitCode, QProcess::ExitStatus status)
{
    collectOutput();
    if (!stdoutBuffer_.isEmpty()) {
        handleLine(stdoutBuffer_);
        stdoutBuffer_.clear();
    }
    collectErrors();
    if (stopRequested_ && stage_ != Stage::Completed) {
        stage_ = Stage::NeedsReview;
        setStatus(tr("本地运行已结束。请核对紫鸟里的发货计划和 Amazon 货件，再决定是否继续。"));
    } else if (stage_ == Stage::Running || stage_ == Stage::AwaitingConfirmation) {
        stage_ = Stage::Failed;
        if (status == QProcess::NormalExit && exitCode == 0)
            setStatus(tr("001 已结束。工作台还没有收到新 FBA 结果，请查看日志和 Amazon 货件。"));
        else
            setStatus(tr("001 运行失败。请查看日志并核对 Amazon 货件。"));
    }
    refreshActions();
}

void AmazonShipmentDialog::refreshActions()
{
    const bool active = process_.state() != QProcess::NotRunning;
    startButton_->setText(stage_ == Stage::AuthRequired ? tr("重新启动 001") : tr("启动 001"));
    startButton_->setEnabled(!active && (stage_ == Stage::Ready || stage_ == Stage::AuthRequired));
    readButton_->setEnabled(active && stage_ == Stage::AwaitingConfirmation && !stopRequested_);
    loginButton_->setVisible(stage_ == Stage::AuthRequired);
    loginButton_->setEnabled(!active && QFileInfo(loginClient_).isFile());
    stopButton_->setEnabled(active && !stopRequested_ && stage_ != Stage::Completed);
    closeButton_->setEnabled(!active);
}

void AmazonShipmentDialog::setStatus(const QString &text)
{
    status_->setText(text);
    refreshActions();
}

void AmazonShipmentDialog::appendLog(const QString &text)
{
    if (!text.isEmpty())
        log_->appendPlainText(text);
}
